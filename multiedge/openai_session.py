"""Run the saved Multiedge agent through the Agents HTTP API using curl."""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid

BASE = "https://api.openai.com/v1/agents/sessions"
PROJECT = "proj_g53SP7yu4g7Q1gJBKGsr2E21"
AGENT = "agent_6b0efa993cb88191bc32caa3cbeeeaba"
OVERRIDES = {
    "model": "gpt-6.2-astra",
    "instructions": "多重边缘交易理念的股票研究助手。它分析个股的动能、成交量结构、相对大盘强度、均线支撑、水平支撑和趋势线，寻找多个技术优势在同一价格区域汇合的首次回调机会。",
    "reasoning": {"effort": "medium", "summary": "auto"},
    "text": {"format": {"type": "text"}, "verbosity": "medium"},
}


def curl_config(key):
    if any(c in key for c in '\r\n"\\'):
        raise ValueError("OPENAI_API_KEY contains invalid characters")
    config = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False)
    os.chmod(config.name, 0o600)
    config.write(f'header = "Authorization: Bearer {key}"\n')
    config.write(f'header = "OpenAI-Project: {PROJECT}"\n')
    config.write('header = "OpenAI-Beta: agents=v1"\nheader = "Content-Type: application/json"\n')
    config.close()
    return config.name


def request(config, url, payload=None, headers=()):
    command = ["curl", "--silent", "--show-error", "--fail-with-body", "--no-buffer", "--config", config]
    for header in headers:
        command += ["-H", header]
    if payload is not None:
        command += ["--data-binary", "@-"]
    command.append(url)
    return subprocess.run(command, input=json.dumps(payload, ensure_ascii=False) if payload is not None else None,
                          text=True, capture_output=True, check=True).stdout


def events(lines):
    data = []
    for line in lines:
        line = line.rstrip("\r\n")
        if not line:
            if data:
                value = "\n".join(data)
                if value != "[DONE]":
                    yield json.loads(value)
                data = []
        elif line.startswith("data:"):
            data.append(line[5:].lstrip(" "))
    if data:
        raise ValueError("Stream ended in the middle of an event")


def handle_actions(config, session_id, actions):
    results = []
    for action in actions:
        if action.get("type") != "function_call":
            raise RuntimeError(f"Unsupported required action: {json.dumps(action, ensure_ascii=False)}")
        results.append({"type": "agent.session.input.tool_result", "turn_id": action["turn_id"],
                        "call_id": action["call_id"], "success": False,
                        "error": f"No application handler is configured for function {action['name']}."})
    if not results:
        raise RuntimeError("Session requires action but did not provide any actions")
    request(config, f"{BASE}/{session_id}/events", {"events": results})


def consume(config, stream, session_id=None):
    completed = False
    parts = set()
    for event in events(stream):
        kind = event.get("type", "unknown")
        session = event.get("session") or {}
        session_id = session.get("id") or event.get("session_id") or session_id
        if kind == "agent.session.turn.output_text.delta":
            parts.add((event.get("item_id"), event.get("output_index"), event.get("content_index")))
            print(event.get("delta", ""), end="", flush=True)
        elif kind == "agent.session.turn.output_text.done":
            part = (event.get("item_id"), event.get("output_index"), event.get("content_index"))
            if part not in parts:
                print(event.get("text", ""), end="", flush=True)
        else:
            print(f"\n[event] {json.dumps(event, ensure_ascii=False)}", file=sys.stderr, flush=True)
        if kind == "agent.session.requires_action":
            if not session_id:
                raise RuntimeError("Required action received without a session ID")
            handle_actions(config, session_id, session.get("required_actions", []))
        if kind in ("error", "agent.session.failed", "agent.session.environment.failed"):
            raise RuntimeError(json.dumps(event, ensure_ascii=False))
        turn = event.get("turn") or {}
        if kind in ("agent.session.turn.failed", "agent.session.turn.cancelled") and not turn.get("subagent_id"):
            raise RuntimeError(json.dumps(event, ensure_ascii=False))
        if kind == "agent.session.turn.completed" and not turn.get("subagent_id"):
            completed = True
            break
    if not completed:
        raise RuntimeError(f"Stream closed before turn completion; recover session and items: {session_id or 'unknown session'}")
    print()
    print(f"Session: {session_id}", file=sys.stderr)
    return session_id


def run(config, message, session_id=None):
    command = ["curl", "--silent", "--show-error", "--fail-with-body", "--no-buffer", "--config", config]
    if session_id:
        command += [f"{BASE}/{session_id}/events?stream=true"]
        process = subprocess.Popen(command, stdout=subprocess.PIPE, text=True, bufsize=1)
        # The server can defer response headers until an event arrives. Give curl
        # time to connect; an interrupted stream is reported for recovery.
        time.sleep(1)
        if process.poll() is not None:
            raise RuntimeError("Could not open the event stream")
        submission = {"events": [{"type": "agent.session.input.message", "input": [
            {"role": "user", "content": [{"type": "input_text", "text": message}]}]}]}
        try:
            request(config, f"{BASE}/{session_id}/events", submission,
                    [f"Idempotency-Key: {uuid.uuid4()}"])
        except Exception:
            process.terminate()
            process.wait()
            raise
    else:
        payload = {"agent_id": AGENT, "agent": OVERRIDES, "environment": {"type": "openai_hosted"},
                   "input": message, "stream": True}
        command += ["--data-binary", "@-", BASE]
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
        process.stdin.write(json.dumps(payload, ensure_ascii=False))
        process.stdin.close()
    try:
        return consume(config, process.stdout, session_id)
    finally:
        process.terminate()
        process.wait()


def main():
    parser = argparse.ArgumentParser(description="Stream a Multiedge Agents API session")
    parser.add_argument("message", help="Initial or follow-up message")
    parser.add_argument("--session-id", help="Continue an existing session")
    args = parser.parse_args()
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        parser.error("Set OPENAI_API_KEY to a project API key")
    if args.session_id and not re.fullmatch(r"sess_[A-Za-z0-9_-]+", args.session_id):
        parser.error("Invalid session ID")
    config = curl_config(key)
    try:
        run(config, args.message, args.session_id)
    except (ValueError, RuntimeError, OSError, subprocess.CalledProcessError) as exc:
        detail = exc.stdout if isinstance(exc, subprocess.CalledProcessError) else str(exc)
        print(f"Error: {detail}", file=sys.stderr)
        return 1
    finally:
        os.unlink(config)
    return 0


if __name__ == "__main__":
    sys.exit(main())
