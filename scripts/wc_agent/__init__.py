"""The agentic chat loop (backend_authority.md phases 3 and 4), the only
implementation: the run controller, the tool registry and the tools, over
ports the server implements against its document store. Pure text logic
comes from wc_text; nothing here touches an editor.

agentic_chat_loop.md names the modules by the TypeScript files they were
ported from (src/agent/run.ts is run.py, tools/documentWrites.ts is
tools/document_writes.py); that TypeScript no longer exists."""
