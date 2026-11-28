# live-assist backend (Stage A)

Isolated meeting-copilot API. Binds to 127.0.0.1:8812. No frontend.

```bash
cd /workspace/gemini-agent-20261120/backend
python3 -m unittest -q tests/test_app.py
# on the server, with .env loaded:
./run.sh
python3 scripts/live_probe.py
```

Environment: `LLM_BASE`, `LLM_KEY`, `LLM_MODEL`, `LLM_TIMEOUT_S`, `ACCESS_TOKEN`, optional `TAVILY_API_KEY` / `BOCHA_API_KEY`. Never commit `.env`.
