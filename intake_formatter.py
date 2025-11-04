# save as intake_formatter.py
from flask import Flask, request, jsonify
import requests, json

OLLAMA_URL = "http://localhost:11434/api/generate"
MODEL      = "gpt-oss:20b"
SYSTEM = """You are a Jira intake formatter. Return ONLY valid JSON with this exact structure:
{
  "new_summary": "string",
  "new_description": "string", 
  "labels": ["string1", "string2"],
  "components": ["string1", "string2"],
  "estimate": number_or_null,
  "acceptance_criteria": ["string1", "string2"],
  "subtasks": [
    {"summary": "string", "description": "string"},
    {"summary": "string", "description": "string"}
  ],
  "comment": "string",
  "marker": "<!--intake-ai-->"
}
Include specific details from the original description in subtask descriptions. Be concise but preserve key specs."""

PROMPT_TMPL = """Project: {project} | IssueType: {issue_type}
Summary: {summary}
Description: {description}

Generate JSON with: improved summary, clean description, acceptance criteria, labels, estimate, and 3-5 subtasks with specific implementation details from the original description.
marker MUST be: <!--intake-ai-->"""

app = Flask(__name__)

def call_ollama(prompt):
    r = requests.post(OLLAMA_URL, json={
        "model": MODEL,
        "prompt": f"{SYSTEM}\n\n{prompt}",
        "stream": False,
        "options": {
            "temperature": 0.1, 
            "top_p": 0.8,
            "top_k": 20,
            "repeat_penalty": 1.1,
            "num_predict": 1500  # Limit response length for speed
        }
    }, timeout=25)  # Stay under Jira's 30s limit
    r.raise_for_status()
    # Ollama returns { 'response': '...string...' }
    txt = r.json().get("response", "").strip()
    # If the model wrapped in code fences, strip them:
    if txt.startswith("```"):
        txt = txt.strip("`").split("\n",1)[1]
    return json.loads(txt)

@app.route("/format", methods=["POST"])  # FIXED: was @app.post("/format")
def format_issue():
    # ── temporary debug ─────────────────────────────────────────────
    print("▶ Content-Type:", request.headers.get("Content-Type"))
    print("▶ Raw body    :", request.get_data(as_text=True))
    # ────────────────────────────────────────────────────────────────
    
    data = request.get_json(force=True) or {}
    prompt = PROMPT_TMPL.format(
        project=data.get("project",""),
        issue_type=data.get("issueType","Task"),
        summary=data.get("summary",""),
        description=data.get("description","")
    )
    
    try:
        out = call_ollama(prompt)
        
        # Debug: Print what the LLM returned
        print("▶ LLM Response:", json.dumps(out, indent=2))
            
    except Exception as e:
        print("▶ LLM Error:", str(e))
        return jsonify({"error": str(e), "marker": "<!--intake-ai-->"}), 200
    
    return jsonify(out), 200

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8001, debug=True)  # Added debug=True for better error messages
