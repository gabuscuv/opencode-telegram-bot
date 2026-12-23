from __future__ import annotations

from telegram_supervisor.opencode_models import (
    AssistantMessage,
    AssistantReasoningPart,
    AssistantTextPart,
    AssistantToolPart,
    CompactionMessage,
    IdleMessage,
    SessionMessages,
    ShellMessage,
    SystemMessage,
    ToolFilePart,
    ToolTextPart,
    UnsupportedAssistantContentPart,
    UnsupportedMessage,
    UserMessage,
)
from telegram_supervisor.session_history import (
    analyze_messages,
    format_completion_details,
    format_session_message,
    format_session_summary,
)
from telegram_supervisor.telegram_formatting import (
    escape_html,
    split_telegram_messages,
)


def mixed_messages_payload() -> dict[str, object]:
    return {
        "data": [
            {
                "id": "msg_1",
                "time": {"created": 1700000000.0},
                "type": "user",
                "text": "Implement the feature and run tests",
            },
            {
                "id": "msg_2",
                "time": {"created": 1700000001.0, "completed": 1700000005.0},
                "type": "assistant",
                "agent": "build",
                "model": {"id": "model", "providerID": "provider"},
                "finish": "tool-calls",
                "content": [
                    {
                        "type": "reasoning",
                        "text": "I should edit src/app.py and run pytest.",
                    },
                    {
                        "type": "tool",
                        "id": "call_1",
                        "name": "edit",
                        "state": {
                            "status": "completed",
                            "input": {"filePath": "src/app.py"},
                            "content": [{"type": "text", "text": "Updated src/app.py"}],
                        },
                        "time": {"created": 1700000002.0},
                    },
                    {
                        "type": "tool",
                        "id": "call_2",
                        "name": "bash",
                        "state": {
                            "status": "completed",
                            "input": {"command": "pytest -q"},
                            "content": [
                                {"type": "text", "text": "3 passed in 0.12s"},
                                {
                                    "type": "file",
                                    "uri": "file:///tmp/coverage.png",
                                    "mime": "image/png",
                                    "name": "coverage.png",
                                },
                            ],
                        },
                        "time": {"created": 1700000003.0},
                    },
                    {
                        "type": "text",
                        "text": (
                            "Implemented the feature in src/app.py and verified it.\n\n"
                            "Tests: pytest -q passed (3 passed)."
                        ),
                    },
                ],
            },
            {
                "id": "msg_3",
                "time": {"created": 1700000006.0},
                "type": "idle",
                "outcome": "succeeded",
            },
        ],
        "cursor": {"previous": None, "next": None},
    }


def test_assistant_message_parses_realistic_mixed_content() -> None:
    messages = SessionMessages.model_validate(mixed_messages_payload())

    assert isinstance(messages.data[0], UserMessage)
    assistant = messages.data[1]
    assert isinstance(assistant, AssistantMessage)
    assert len(assistant.content) == 4
    assert isinstance(assistant.content[0], AssistantReasoningPart)
    assert isinstance(assistant.content[1], AssistantToolPart)
    assert isinstance(assistant.content[3], AssistantTextPart)
    assert assistant.text == (
        "Implemented the feature in src/app.py and verified it.\n\n"
        "Tests: pytest -q passed (3 passed)."
    )
    assert "3 passed in 0.12s" not in assistant.text
    assert "I should edit" not in assistant.text
    assert assistant.tool_parts[0].name == "edit"
    assert assistant.tool_parts[1].output_files[0] == ToolFilePart(
        type="file",
        uri="file:///tmp/coverage.png",
        mime="image/png",
        name="coverage.png",
    )
    assert assistant.tool_parts[1].state.content[0] == ToolTextPart(
        type="text",
        text="3 passed in 0.12s",
    )
    assert messages.assistant_texts == [assistant.text]
    assert isinstance(messages.data[2], IdleMessage)


def test_unsupported_content_and_message_types_are_preserved_not_fatal() -> None:
    messages = SessionMessages.model_validate(
        {
            "data": [
                {
                    "id": "msg_1",
                    "time": {"created": 1.0},
                    "type": "assistant",
                    "agent": "build",
                    "model": {"id": "m", "providerID": "p"},
                    "content": [
                        {"type": "text", "text": "Visible text"},
                        {"type": "image", "mime": "image/png", "data": "abc"},
                    ],
                },
                {
                    "id": "msg_2",
                    "time": {"created": 2.0},
                    "type": "system",
                    "text": "System note",
                },
                {
                    "id": "msg_3",
                    "time": {"created": 3.0},
                    "type": "shell",
                    "shellID": "shell_1",
                    "command": "ls",
                    "status": "exited",
                    "exit": 0,
                    "output": {"output": "file.txt", "cursor": 0, "size": 8, "truncated": False},
                },
                {
                    "id": "msg_4",
                    "time": {"created": 4.0},
                    "type": "compaction",
                    "status": "completed",
                    "reason": "manual",
                    "summary": "Compacted summary",
                },
                {
                    "id": "msg_5",
                    "time": {"created": 5.0},
                    "type": "brand-new-message",
                    "text": "future",
                },
            ],
            "cursor": {"previous": None, "next": None},
        }
    )

    assistant = messages.data[0]
    assert isinstance(assistant, AssistantMessage)
    assert assistant.text == "Visible text"
    assert isinstance(assistant.content[1], UnsupportedAssistantContentPart)
    assert assistant.unsupported_content_types == ["image"]
    assert isinstance(messages.data[1], SystemMessage)
    assert isinstance(messages.data[2], ShellMessage)
    assert isinstance(messages.data[3], CompactionMessage)
    assert isinstance(messages.data[4], UnsupportedMessage)
    assert "unsupported message type" in format_session_message(messages.data[4])


def test_completion_analysis_extracts_details_and_prioritises_final_text() -> None:
    messages = SessionMessages.model_validate(mixed_messages_payload())
    summary = analyze_messages(messages)

    assert summary.final_response is not None
    assert summary.final_response.startswith("Implemented the feature in src/app.py")
    assert summary.files == ("src/app.py",)
    assert len(summary.commands) == 1
    command = summary.commands[0]
    assert command.tool_name == "bash"
    assert command.command == "pytest -q"
    assert command.status == "completed"
    assert command.output_excerpt is not None and "3 passed" in command.output_excerpt
    assert summary.incomplete is False

    details = format_completion_details(summary)
    assert details is not None
    assert "Files created or modified:" in details
    assert "- src/app.py" in details
    assert "bash: pytest -q [completed]" in details
    assert "3 passed" in details
    assert "reasoning" not in details.lower()


def test_completion_analysis_handles_unavailable_final_response_and_warnings() -> None:
    messages = SessionMessages.model_validate(
        {
            "data": [
                {
                    "id": "msg_1",
                    "time": {"created": 1.0},
                    "type": "assistant",
                    "agent": "build",
                    "model": {"id": "m", "providerID": "p"},
                    "finish": "length",
                    "content": [
                        {
                            "type": "reasoning",
                            "text": "Partial reasoning context from the session.",
                        },
                        {
                            "type": "tool",
                            "id": "call_1",
                            "name": "write",
                            "state": {
                                "status": "completed",
                                "input": {"path": "src/new_file.py"},
                                "content": [{"type": "text", "text": "Wrote file"}],
                            },
                            "time": {"created": 2.0},
                        },
                        {
                            "type": "tool",
                            "id": "call_2",
                            "name": "bash",
                            "state": {
                                "status": "error",
                                "input": {"command": "pytest -q"},
                                "error": {"type": "tool_error", "message": "tests failed"},
                            },
                            "time": {"created": 3.0},
                        },
                        {"type": "image", "mime": "image/png"},
                    ],
                }
            ],
            "cursor": {"previous": None, "next": None},
        }
    )

    summary = analyze_messages(messages)
    assert summary.final_response is None
    assert summary.incomplete is True
    assert summary.fallback_summary is not None
    assert "Partial reasoning context" in summary.fallback_summary
    assert "src/new_file.py" in summary.files
    assert len(summary.commands) == 1
    assert summary.commands[0].status == "error"
    assert any("Unsupported assistant content block type 'image'" in w for w in summary.warnings)
    assert any("finished with 'length'" in w for w in summary.warnings)
    assert any("Tool 'bash' failed" in w for w in summary.warnings)

    details = format_completion_details(summary, include_fallback=True)
    assert details is not None
    assert "Best available assistant context:" in details
    assert "Summary incomplete:" in details
    assert "src/new_file.py" in details

    session_summary = format_session_summary(messages)
    assert "Best available summary:" in session_summary
    assert "Summary incomplete:" in session_summary


def test_format_session_message_renders_non_text_content_readably() -> None:
    messages = SessionMessages.model_validate(mixed_messages_payload())
    rendered = format_session_message(messages.data[1])

    assert "Assistant:" in rendered
    assert "Reasoning" in rendered or "reasoning" in rendered
    assert "Tool: edit" in rendered
    assert "filePath=src/app.py" in rendered
    assert "Tool: bash" in rendered
    assert "pytest -q" in rendered
    assert "3 passed" in rendered
    assert "Implemented the feature" in rendered
    assert "{" not in rendered.replace('{"text":', "")  # no raw JSON for tool inputs
    assert "coverage.png" not in rendered or "[file]" in rendered


def test_escape_html_and_split_telegram_messages_preserve_content() -> None:
    escaped = escape_html("<script>alert('x & y')</script>")
    assert "<script>" not in escaped
    assert "&lt;script&gt;" in escaped
    assert "&amp;" in escaped

    long_text = "<b>" + escape_html("line <x> & more\n") * 600 + "</b>"
    chunks = split_telegram_messages(long_text, max_length=500)
    assert len(chunks) > 1
    assert all(len(chunk) <= 500 for chunk in chunks)
    assert all(chunk.count("<b>") == chunk.count("</b>") for chunk in chunks)
    joined = "".join(chunks).replace("<b>", "").replace("</b>", "")
    original = long_text.replace("<b>", "").replace("</b>", "")
    assert joined == original
