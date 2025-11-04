import os, json, re, requests, ollama
from fastapi import FastAPI, Request, BackgroundTasks

JIRA_URL   = os.getenv("JIRA_BASE_URL")      # https://your.atlassian.net
JIRA_USER  = os.getenv("JIRA_USER")          # you@example.com
JIRA_TOKEN = os.getenv("JIRA_TOKEN")         # API token
MODEL      = "gpt-oss:20b"

def jira(m, p, **kw):
    r = requests.request(m, f"{JIRA_URL}{p}",
        auth=(JIRA_USER, JIRA_TOKEN),
        headers={"Accept":"application/json","Content-Type":"application/json"},
        timeout=10, **kw)
    r.raise_for_status()

app = FastAPI()

def handle_event(pl):
    key  = pl.get("key")
    desc = (pl.get("description") or "").strip()
    if not key or not desc:
        print("▶ bad payload"); return

    sys_prompt = ("You are a Jira assistant. If text is a question, answer in ONE "
                  "sentence; else summarise in 1–2. Plain text only.")
    llm = ollama.chat(model=MODEL,
            messages=[{"role":"system","content":sys_prompt},
                      {"role":"user","content":desc}])["message"]["content"]

    clean = re.sub(r"<[^>]+>", "", llm.strip("` \n")) or "⚠️ LLM empty."
    adf = {"type":"doc","version":1,"content":[
           {"type":"paragraph","content":[
            {"type":"text","text":f"_AI reply:_ {clean}"}]}]}

    try:
        jira("POST", f"/rest/api/3/issue/{key}/comment", json={"body": adf})
    except requests.exceptions.HTTPError as e:
        print("▶ Jira said:", e)

@app.post("/jira-hook")
async def jira_hook(req: Request, bg: BackgroundTasks):
    try:
        payload = json.loads(await req.body())
    except json.JSONDecodeError:
        print("▶ non-JSON payload – ignored"); return {"status":"ignored"}
    bg.add_task(handle_event, payload)
    return {"status":"queued"}
