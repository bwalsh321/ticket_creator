# Master Jira AI Agent - Meeting Notes to Perfect Tickets + Admin Validation + Governance
# Fixed comment posting and token handling

from fastapi import FastAPI, Request, HTTPException, BackgroundTasks
from pydantic import BaseModel
import os, queue, threading, time, json, hmac, hashlib
import requests
from typing import Dict, List, Optional, Any
from datetime import datetime, timedelta

# Environment setup
SECRET = os.environ.get("WEBHOOK_SECRET", "test-secret-123")
JIRA_BASE_URL = os.environ.get("JIRA_BASE_URL", "https://evolutionsolutions.atlassian.net")
JIRA_TOKEN = os.environ.get("JIRA_TOKEN", "")
JIRA_EMAIL = os.environ.get("JIRA_EMAIL", "")  # For basic auth if needed
OLLAMA_URL = "http://127.0.0.1:11434/api/generate"
MODEL = "gpt-oss:20b"

app = FastAPI(docs_url=None, redoc_url=None)
jobs = queue.Queue()

# Debug startup info
print("🔧 Environment Variables:")
print(f"   WEBHOOK_SECRET: {SECRET[:10]}..." if SECRET else "   WEBHOOK_SECRET: Not set")
print(f"   JIRA_BASE_URL: {JIRA_BASE_URL}")
print(f"   JIRA_TOKEN: {JIRA_TOKEN[:10]}..." if JIRA_TOKEN else "   JIRA_TOKEN: Not set")
print(f"   JIRA_EMAIL: {JIRA_EMAIL}" if JIRA_EMAIL else "   JIRA_EMAIL: Not set")
print(f"   OLLAMA_URL: {OLLAMA_URL}")
print(f"   MODEL: {MODEL}")
print()

if not JIRA_TOKEN:
    print("⚠️  WARNING: No JIRA_TOKEN set - running in read-only mode")
    print("   Set JIRA_TOKEN environment variable to enable Jira updates")
    print("   Get token from: https://id.atlassian.com/manage-profile/security/api-tokens")
    print()

# ========================= AI PERSONALITIES =========================

PROMPTS = {
    "pm_enhancer": """You transform meeting notes, brain dumps, and messy ticket descriptions into professional Jira stories.

INPUT: Raw meeting transcripts, scattered notes, or unclear requirements
OUTPUT: Clean JSON with proper ticket structure

You excel at:
- Extracting actionable requirements from rambling meeting discussions  
- Breaking complex ideas into clear, implementable user stories
- Adding missing context that dev teams need (technical details, edge cases)
- Creating realistic acceptance criteria from vague requirements
- Suggesting story point estimates based on complexity
- Identifying when something should be split into multiple tickets

CRITICAL: Never invent features not mentioned. If key info is missing, note it in comments.
Format: Return ONLY valid JSON matching this structure:
{
  "new_summary": "Clear, action-oriented summary",
  "new_description": "Professional description with context and technical details", 
  "acceptance_criteria": ["Given X when Y then Z", "Given A when B then C"],
  "estimate": 5.0,
  "labels": ["backend", "api"],
  "subtasks": [{"summary": "Task name", "description": "Detailed task description"}],
  "comment": "What I improved and any questions for the team",
  "marker": "<!--pm-ai-->"
}""",

    "admin_validator": """You are a Jira admin who validates field requests and can auto-create approved fields.

INPUT: Field creation request with duplicate check results and extracted details
OUTPUT: Validation decision with optional auto-creation

You check for:
- Real duplicate conflicts (based on actual Jira data provided)
- Naming convention compliance 
- Missing required information for implementation
- Security or compliance concerns

When request is APPROVED and has all needed info, you can auto-create the field.
When REJECTED or NEEDS_INFO, explain what's missing.

Format: Return ONLY valid JSON:
{
  "status": "approved|rejected|needs_info",
  "auto_create": true|false,
  "field_name": "Cleaned up field name",
  "field_type": "select|text|textarea|number|date|multiselect",
  "field_description": "Professional description for the field",
  "field_options": ["Option1", "Option2", "Option3"],
  "issues": ["List of problems found"],
  "suggestions": ["Alternative approaches or improvements"],
  "comment": "Professional explanation for the requester",
  "marker": "<!--admin-validation-->"
}""",

    "governance_bot": """You maintain Jira hygiene and enforce conventions automatically.

INPUT: JQL search results or specific tickets that need cleanup
OUTPUT: Actions to fix governance violations

You handle:
- Stale tickets (no updates >7 days) - add nudging comments
- Missing required fields (estimates, labels, assignees)  
- Incorrect labeling or component assignments
- Policy violations (naming conventions, workflow states)
- Orphaned or misconfigured items

Be helpful but firm about governance. Explain why standards matter.

Format: Return ONLY valid JSON:
{
  "actions": [
    {"type": "update_issue", "issueKey": "PROJ-123", "fields": {"labels": ["updated-label"]}},
    {"type": "add_comment", "issueKey": "PROJ-123", "comment": "Governance reminder message"}
  ],
  "summary": "What was fixed and why",
  "marker": "<!--governance-bot-->"
}"""
}

# ========================= IMPROVED JIRA API =========================

class JiraAPI:
    def __init__(self, base_url: str, token: str, email: str = ""):
        self.base_url = base_url.rstrip('/')
        self.token = token
        self.email = email
        self.session = requests.Session()
        
        if token and email:
            # Basic auth with email + token
            print(f"🔐 Using Basic Auth (email + token)")
            import base64
            credentials = base64.b64encode(f"{email}:{token}".encode()).decode()
            self.session.headers.update({
                "Authorization": f"Basic {credentials}",
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": "Jira-AI-Bot/1.0"
            })
        elif token:
            # Bearer token auth
            print(f"🔐 Using Bearer Token Auth")
            self.session.headers.update({
                "Authorization": f"Bearer {token}",
                "Accept": "application/json", 
                "Content-Type": "application/json",
                "User-Agent": "Jira-AI-Bot/1.0"
            })
        else:
            print(f"⚠️  No authentication configured")
    
    def get_all_custom_fields(self) -> Dict:
        """Get all custom fields in the Jira instance"""
        try:
            url = f"{self.base_url}/rest/api/3/field"
            print(f"🔍 Fetching all custom fields...")
            
            response = self.session.get(url)
            response.raise_for_status()
            
            fields = response.json()
            custom_fields = [f for f in fields if f.get("custom", False)]
            
            print(f"📊 Found {len(custom_fields)} custom fields in Jira")
            return {"success": True, "fields": custom_fields}
            
        except Exception as e:
            print(f"❌ Failed to fetch custom fields: {e}")
            return {"error": str(e)}
    
    def check_duplicate_field(self, field_name: str) -> Dict:
        """Check if a custom field with similar name already exists"""
        try:
            all_fields = self.get_all_custom_fields()
            
            if "error" in all_fields:
                return all_fields
            
            field_name_lower = field_name.lower().strip()
            duplicates = []
            similar = []
            
            for field in all_fields["fields"]:
                existing_name = field.get("name", "").lower().strip()
                field_id = field.get("id", "")
                
                # Exact match (ignoring case and whitespace)
                if existing_name == field_name_lower:
                    duplicates.append({
                        "id": field_id,
                        "name": field.get("name", ""),
                        "type": "exact"
                    })
                
                # Similar match (contains or fuzzy)
                elif (field_name_lower in existing_name or 
                      existing_name in field_name_lower or
                      self._similarity_score(field_name_lower, existing_name) > 0.7):
                    similar.append({
                        "id": field_id,
                        "name": field.get("name", ""),
                        "type": "similar"
                    })
            
            return {
                "success": True,
                "duplicates": duplicates,
                "similar": similar,
                "total_checked": len(all_fields["fields"])
            }
            
        except Exception as e:
            print(f"❌ Failed to check duplicates: {e}")
            return {"error": str(e)}
    
    def create_custom_field(self, field_name: str, field_type: str, description: str = "", options: List[str] = None) -> Dict:
        """Create a new custom field"""
        try:
            # Map common field types to Jira field types
            type_mapping = {
                "select": "com.atlassian.jira.plugin.system.customfieldtypes:select",
                "multiselect": "com.atlassian.jira.plugin.system.customfieldtypes:multiselect", 
                "text": "com.atlassian.jira.plugin.system.customfieldtypes:textfield",
                "textarea": "com.atlassian.jira.plugin.system.customfieldtypes:textarea",
                "number": "com.atlassian.jira.plugin.system.customfieldtypes:float",
                "date": "com.atlassian.jira.plugin.system.customfieldtypes:datepicker",
                "datetime": "com.atlassian.jira.plugin.system.customfieldtypes:datetime",
                "user": "com.atlassian.jira.plugin.system.customfieldtypes:userpicker",
                "checkbox": "com.atlassian.jira.plugin.system.customfieldtypes:multicheckboxes"
            }
            
            jira_field_type = type_mapping.get(field_type.lower(), type_mapping["text"])
            
            payload = {
                "name": field_name,
                "description": description or f"Custom field: {field_name}",
                "type": jira_field_type,
                "searcherKey": "com.atlassian.jira.plugin.system.customfieldtypes:textsearcher"
            }
            
            # Set appropriate searcher based on type
            if "select" in jira_field_type:
                payload["searcherKey"] = "com.atlassian.jira.plugin.system.customfieldtypes:multiselectsearcher"
            elif "date" in jira_field_type:
                payload["searcherKey"] = "com.atlassian.jira.plugin.system.customfieldtypes:daterange"
            elif "number" in jira_field_type or "float" in jira_field_type:
                payload["searcherKey"] = "com.atlassian.jira.plugin.system.customfieldtypes:exactnumber"
            
            print(f"🛠️  Creating custom field: {field_name}")
            print(f"   Type: {jira_field_type}")
            print(f"   Description: {description}")
            
            url = f"{self.base_url}/rest/api/3/field"
            response = self.session.post(url, json=payload)
            
            if response.status_code == 201:
                field_data = response.json()
                field_id = field_data.get("id")
                print(f"✅ Field created successfully! ID: {field_id}")
                
                # Add options if it's a select field and options were provided
                if options and "select" in jira_field_type and field_id:
                    print(f"🎚️  Adding {len(options)} options to select field...")
                    options_result = self.add_field_options(field_id, options)
                    field_data["options_result"] = options_result
                
                return {"success": True, "field": field_data}
            else:
                print(f"❌ Field creation failed: {response.status_code} - {response.text[:300]}")
                return {"error": f"HTTP {response.status_code}: {response.text[:300]}"}
                
        except Exception as e:
            print(f"❌ Field creation error: {e}")
            return {"error": str(e)}
    
    def add_field_options(self, field_id: str, options: List[str]) -> Dict:
        """Add options to a select/multiselect custom field"""
        try:
            # Try the field configuration context approach first
            # Get field configurations
            config_url = f"{self.base_url}/rest/api/3/field/{field_id}/contexts"
            print(f"🔍 Getting field contexts for {field_id}...")
            
            config_response = self.session.get(config_url)
            if config_response.status_code != 200:
                print(f"❌ Failed to get contexts: {config_response.text[:200]}")
                return {"error": f"Failed to get field contexts: {config_response.text[:200]}"}
            
            contexts = config_response.json()
            if not contexts.get("values"):
                print(f"❌ No contexts found for field {field_id}")
                return {"error": "No field contexts found"}
            
            # Use the first context (usually the global one)
            context_id = contexts["values"][0]["id"]
            print(f"📋 Using context ID: {context_id}")
            
            # Add options to the context
            options_url = f"{self.base_url}/rest/api/3/field/{field_id}/context/{context_id}/option"
            
            created_options = []
            for option_value in options:
                payload = {
                    "options": [
                        {
                            "value": option_value
                        }
                    ]
                }
                
                print(f"   Adding option: {option_value}")
                response = self.session.post(options_url, json=payload)
                
                if response.status_code == 201:
                    option_data = response.json()
                    created_options.extend(option_data.get("options", []))
                    print(f"   ✅ Option '{option_value}' added")
                else:
                    print(f"   ❌ Failed to add option '{option_value}': {response.text[:200]}")
            
            return {
                "success": True,
                "options_created": len(created_options),
                "options": created_options,
                "context_id": context_id
            }
            
        except Exception as e:
            print(f"❌ Options creation error: {e}")
            return {"error": str(e)}
    
    def get_all_projects(self) -> Dict:
        """Get all projects for field configuration"""
        try:
            url = f"{self.base_url}/rest/api/3/project"
            response = self.session.get(url)
            response.raise_for_status()
            
            projects = response.json()
            print(f"📋 Found {len(projects)} projects")
            
            return {"success": True, "projects": projects}
            
        except Exception as e:
            print(f"❌ Failed to fetch projects: {e}")
            return {"error": str(e)}
    
    def _similarity_score(self, str1: str, str2: str) -> float:
        """Simple similarity score between two strings"""
        # Remove common words and normalize
        common_words = {"field", "custom", "the", "a", "an", "is", "was", "are", "were"}
        
        def normalize(s):
            words = s.replace("-", " ").replace("_", " ").split()
            return " ".join([w for w in words if w not in common_words])
        
        norm1 = normalize(str1)
        norm2 = normalize(str2)
        
        if not norm1 or not norm2:
            return 0.0
        
        # Simple word overlap score
        words1 = set(norm1.split())
        words2 = set(norm2.split())
        
        if not words1 or not words2:
            return 0.0
        
        intersection = words1.intersection(words2)
        union = words1.union(words2)
        
        return len(intersection) / len(union) if union else 0.0
    
    def test_connection(self) -> Dict:
        """Test API connection"""
        try:
            response = self.session.get(f"{self.base_url}/rest/api/3/myself")
            if response.status_code == 200:
                user_data = response.json()
                print(f"✅ Connected to Jira as: {user_data.get('displayName', 'Unknown')}")
                return {"success": True, "user": user_data}
            else:
                print(f"❌ Connection test failed: {response.status_code} - {response.text[:200]}")
                return {"error": f"HTTP {response.status_code}: {response.text[:200]}"}
        except Exception as e:
            print(f"❌ Connection test failed: {e}")
            return {"error": str(e)}
    
    def get_issue(self, issue_key: str) -> Dict:
        """Fetch full issue details"""
        url = f"{self.base_url}/rest/api/3/issue/{issue_key}"
        print(f"🔍 Fetching: {url}")
        
        try:
            response = self.session.get(url)
            print(f"📊 Status: {response.status_code} - {response.reason}")
            
            if response.status_code != 200:
                print(f"❌ Error response: {response.text[:300]}")
            
            response.raise_for_status()
            return response.json()
        except Exception as e:
            print(f"❌ Fetch error: {e}")
            return {"error": str(e)}
    
    def add_comment(self, issue_key: str, comment: str) -> Dict:
        """Add comment to issue with better error handling"""
        try:
            # Use Atlassian Document Format
            payload = {
                "body": {
                    "type": "doc",
                    "version": 1,
                    "content": [
                        {
                            "type": "paragraph",
                            "content": [
                                {
                                    "type": "text",
                                    "text": comment
                                }
                            ]
                        }
                    ]
                }
            }
            
            url = f"{self.base_url}/rest/api/3/issue/{issue_key}/comment"
            print(f"💬 Adding comment to {issue_key}...")
            print(f"   URL: {url}")
            print(f"   Comment length: {len(comment)} chars")
            
            response = self.session.post(url, json=payload)
            
            print(f"📊 Comment response: {response.status_code}")
            
            if response.status_code == 201:
                print(f"✅ Comment added successfully!")
                return {"success": True, "comment_id": response.json().get("id")}
            else:
                print(f"❌ Comment failed: {response.text[:500]}")
                return {"error": f"HTTP {response.status_code}: {response.text[:200]}"}
                
        except Exception as e:
            print(f"❌ Comment error: {e}")
            return {"error": str(e)}
    
    def update_issue(self, issue_key: str, fields: Dict) -> Dict:
        """Update issue fields"""
        try:
            payload = {"fields": fields}
            url = f"{self.base_url}/rest/api/3/issue/{issue_key}"
            
            print(f"🔄 Updating {issue_key} with fields: {list(fields.keys())}")
            
            response = self.session.put(url, json=payload)
            
            if response.status_code == 204:
                print(f"✅ Issue updated successfully!")
                return {"success": True}
            else:
                print(f"❌ Update failed: {response.status_code} - {response.text[:200]}")
                return {"error": f"HTTP {response.status_code}: {response.text[:200]}"}
                
        except Exception as e:
            print(f"❌ Update error: {e}")
            return {"error": str(e)}

# ========================= AI ENGINE =========================

def call_ollama(prompt: str, system_prompt: str) -> Dict:
    """Call local Ollama with improved timeout and fallback"""
    try:
        # Shorter, more focused prompt for faster response
        full_prompt = f"{system_prompt}\n\nAnalyze this request:\n{prompt}\n\nReturn JSON only:"
        
        print(f"🤖 Calling Ollama model: {MODEL}")
        print(f"📏 Prompt length: {len(full_prompt)} chars")
        
        # Increased timeout and optimized parameters for speed
        response = requests.post(OLLAMA_URL, json={
            "model": MODEL,
            "prompt": full_prompt,
            "stream": False,
            "options": {
                "temperature": 0.1,
                "top_p": 0.9,
                "top_k": 20,           # Reduced for speed
                "num_predict": 1000,   # Reduced for speed
                "num_ctx": 2048        # Smaller context for speed
            }
        }, timeout=60)  # Increased timeout
        
        response.raise_for_status()
        result = response.json()
        text = result.get("response", "").strip()
        
        print(f"✅ Ollama responded with {len(text)} characters")
        
        # Strip code fences if model added them
        if text.startswith("```"):
            lines = text.split('\n')
            if len(lines) > 1:
                text = '\n'.join(lines[1:])
        if text.endswith("```"):
            lines = text.split('\n')
            if len(lines) > 1:
                text = '\n'.join(lines[:-1])
        
        # Clean up common JSON issues
        text = text.strip()
        if not text.startswith('{'):
            # Find first { if response has extra text
            start = text.find('{')
            if start != -1:
                text = text[start:]
        
        return json.loads(text)
        
    except requests.exceptions.Timeout as e:
        print(f"⏰ Ollama timeout after 60s - model might be too slow")
        return get_fallback_response(prompt, "timeout")
    except json.JSONDecodeError as e:
        print(f"❌ Invalid JSON from AI: {e}")
        print(f"Raw response: {text[:200] if 'text' in locals() else 'No response'}")
        return get_fallback_response(prompt, "invalid_json", text if 'text' in locals() else "")
    except Exception as e:
        print(f"❌ AI call failed: {e}")
        return get_fallback_response(prompt, "error", str(e))

def get_fallback_response(prompt: str, error_type: str, details: str = "") -> Dict:
    """Generate a reasonable fallback response when AI fails"""
    
    prompt_lower = prompt.lower()
    
    # Admin validation fallback
    if any(word in prompt_lower for word in ["field", "custom", "admin", "create", "configuration"]):
        return {
            "status": "needs_info",
            "issues": [
                "AI validation service temporarily unavailable",
                "Manual review required for this admin request"
            ],
            "suggestions": [
                "Please provide detailed specifications for the requested change",
                "Include project scope, naming conventions, and business justification",
                "Contact Jira admin team for manual review"
            ],
            "comment": f"🤖 AI validation temporarily unavailable ({error_type}). This admin request requires manual review. Please ensure you've provided all necessary details including project scope, field configuration, and business justification.",
            "marker": f"<!--admin-validation-fallback-{error_type}-->"
        }
    
    # PM enhancement fallback
    return {
        "new_summary": "AI Enhancement Pending",
        "new_description": "This ticket is queued for AI enhancement but the service is temporarily unavailable. Manual review recommended.",
        "comment": f"🤖 AI enhancement temporarily unavailable ({error_type}). Ticket marked for manual review.",
        "marker": f"<!--pm-ai-fallback-{error_type}-->"
    }

# ========================= AUTO-DETECTION =========================

def build_issue_from_webhook(webhook_data: Dict) -> Dict:
    """Build proper issue structure from webhook data"""
    issue_key = webhook_data.get("issueKey")
    
    if webhook_data.get("issue") and webhook_data["issue"].get("fields"):
        return webhook_data["issue"]
    
    issue_data = {
        "key": issue_key,
        "fields": {
            "summary": webhook_data.get("summary", ""),
            "issuetype": {"name": webhook_data.get("issueType", "Task")},
            "project": {"key": issue_key.split("-")[0] if issue_key and "-" in issue_key else "UNKNOWN"},
            "assignee": None,
            "labels": [],
            "status": {"name": "To Do"}
        }
    }
    
    description_text = webhook_data.get("description", "")
    if description_text:
        issue_data["fields"]["description"] = {
            "type": "doc",
            "version": 1,
            "content": [
                {
                    "type": "paragraph",
                    "content": [
                        {
                            "type": "text",
                            "text": description_text
                        }
                    ]
                }
            ]
        }
    
    return issue_data

def detect_ai_mode(issue_data: Dict) -> str:
    """Auto-detect AI personality"""
    fields = issue_data.get("fields", {})
    summary = (fields.get("summary") or "").lower()
    
    description = ""
    desc_obj = fields.get("description")
    if desc_obj and isinstance(desc_obj, dict):
        content = desc_obj.get("content", [])
        for block in content:
            if block.get("type") == "paragraph":
                for item in block.get("content", []):
                    if item.get("type") == "text":
                        description += item.get("text", "")
    description = description.lower()
    
    # Admin request detection
    admin_keywords = [
        "custom field", "field", "workflow", "permission", "scheme", "configuration",
        "admin", "create field", "add field", "new field", "screen", "role"
    ]
    
    if any(keyword in summary + " " + description for keyword in admin_keywords):
        return "admin_validator"
    
    # Meeting notes detection
    meeting_keywords = [
        "meeting notes", "transcript", "brain dump", "requirements gathering"
    ]
    
    if any(keyword in summary + " " + description for keyword in meeting_keywords):
        return "pm_enhancer"
    
    if len(description) > 500:
        return "pm_enhancer"
    
    return "pm_enhancer"  # Default

def analyze_ticket_health(issue_data: Dict) -> Dict:
    """Analyze ticket health"""
    fields = issue_data.get("fields", {})
    
    health_issues = []
    suggestions = []
    
    if not fields.get("assignee"):
        health_issues.append("No assignee")
        suggestions.append("Assign to appropriate team member")
    
    description = ""
    desc_obj = fields.get("description")
    if desc_obj and isinstance(desc_obj, dict):
        content = desc_obj.get("content", [])
        for block in content:
            if block.get("type") == "paragraph":
                for item in block.get("content", []):
                    if item.get("type") == "text":
                        description += item.get("text", "")
    
    if not description or len(description) < 50:
        health_issues.append("Missing or minimal description")
        suggestions.append("Add detailed requirements and context")
    
    if not fields.get("components"):
        health_issues.append("No components assigned")
        suggestions.append("Tag with relevant component")
    
    if not fields.get("labels"):
        health_issues.append("No labels")
        suggestions.append("Add categorization labels")
    
    return {
        "issues": health_issues,
        "suggestions": suggestions,
        "health_score": max(0, 10 - len(health_issues) * 2)
    }

# ========================= PROCESSORS =========================

def process_admin_validation_auto(issue_data: Dict, health_info: Dict) -> Dict:
    """ENHANCED: Admin validation with REAL duplicate checking AND auto-creation"""
    issue_key = issue_data["key"]
    fields = issue_data["fields"]
    
    summary = fields["summary"]
    
    # Extract description
    description = ""
    desc_obj = fields.get("description")
    if desc_obj and isinstance(desc_obj, dict):
        content = desc_obj.get("content", [])
        for block in content:
            if block.get("type") == "paragraph":
                for item in block.get("content", []):
                    if item.get("type") == "text":
                        description += item.get("text", "")
    
    print(f"🛡️  Processing admin validation for: {summary}")
    
    # STEP 1: Extract field details from request
    field_details = extract_field_details_from_request(summary, description)
    field_name = field_details["field_name"]
    
    print(f"📝 Extracted field details:")
    print(f"   Name: {field_name}")
    print(f"   Type: {field_details['field_type']}")
    print(f"   Options: {field_details['field_options']}")
    
    # STEP 2: Actually check for duplicates if we have API access
    duplicate_check_results = ""
    duplicate_check = {}
    if JIRA_TOKEN and field_name:
        print(f"🔍 Checking for duplicate field: '{field_name}'")
        jira = JiraAPI(JIRA_BASE_URL, JIRA_TOKEN, JIRA_EMAIL)
        duplicate_check = jira.check_duplicate_field(field_name)
        
        if "error" not in duplicate_check:
            duplicates = duplicate_check.get("duplicates", [])
            similar = duplicate_check.get("similar", [])
            total_checked = duplicate_check.get("total_checked", 0)
            
            print(f"📊 Checked {total_checked} custom fields")
            print(f"🎯 Found {len(duplicates)} exact duplicates")
            print(f"🔍 Found {len(similar)} similar fields")
            
            duplicate_check_results = f"""
REAL DUPLICATE CHECK RESULTS - THIS IS ACTUAL DATA FROM YOUR JIRA INSTANCE:
✅ Checked {total_checked} existing custom fields in Jira
🎯 Exact duplicates found: {len(duplicates)}
🔍 Similar fields found: {len(similar)}

"""
            if duplicates:
                duplicate_check_results += "EXACT DUPLICATES FOUND:\n"
                for dup in duplicates:
                    duplicate_check_results += f"• '{dup['name']}' (ID: {dup['id']})\n"
                duplicate_check_results += "\n"
            
            if similar:
                duplicate_check_results += "SIMILAR FIELDS FOUND:\n"
                for sim in similar:
                    duplicate_check_results += f"• '{sim['name']}' (ID: {sim['id']})\n"
                duplicate_check_results += "\n"
            
            if not duplicates and not similar:
                duplicate_check_results += "✅ CONFIRMED: No duplicates or similar fields found - field name appears unique!\n"
                duplicate_check_results += "✅ Safe to proceed with field creation.\n\n"
        else:
            duplicate_check_results = f"⚠️ Could not check for duplicates: {duplicate_check['error']}\n\n"
            print(f"❌ Duplicate check failed: {duplicate_check['error']}")
    else:
        duplicate_check_results = "⚠️ Cannot check for duplicates - no API access or field name not detected\n\n"
        print(f"⚠️ Skipping duplicate check - Token: {bool(JIRA_TOKEN)}, Field name: '{field_name}'")
    
    # STEP 3: Build enhanced validation context with REAL data
    validation_context = f"""
    ADMIN REQUEST ANALYSIS:
    Request Summary: {summary}
    Request Description: {description}
    
    EXTRACTED FIELD DETAILS:
    Field Name: {field_name or 'Could not extract'}
    Field Type: {field_details['field_type']}
    Field Options: {field_details['field_options']}
    
    {duplicate_check_results}
    
    HEALTH ISSUES:
    {', '.join(health_info['issues'])}
    
    CRITICAL INSTRUCTIONS:
    - Use ONLY the real duplicate check results above
    - Do NOT assume or guess about duplicates
    - If the duplicate check shows "No duplicates found", then there are NO duplicates
    - Only flag duplicate issues if actual duplicates were found in the real data above
    - If no real duplicates found and request has sufficient detail, APPROVE it
    
    TASK: Validate this admin request using ONLY the real duplicate check results above. 
    If APPROVED and you have all needed info, set auto_create=true to create the field automatically.
    """
    
    # Call AI with real data
    ai_result = call_ollama(validation_context, PROMPTS["admin_validator"])
    
    if "error" in ai_result:
        print(f"❌ AI validation failed: {ai_result['error']}")
        return ai_result
    
    print(f"✅ Admin validation complete!")
    print(f"📊 Status: {ai_result.get('status', 'unknown')}")
    print(f"🔧 Auto-create: {ai_result.get('auto_create', False)}")
    
    # STEP 4: Auto-create field if approved and auto_create is true
    field_creation_result = None
    if (JIRA_TOKEN and 
        ai_result.get("status") == "approved" and 
        ai_result.get("auto_create") and
        ai_result.get("field_name")):
        
        print(f"🚀 Auto-creating field as requested by AI...")
        jira = JiraAPI(JIRA_BASE_URL, JIRA_TOKEN, JIRA_EMAIL)
        
        field_creation_result = jira.create_custom_field(
            field_name=ai_result["field_name"],
            field_type=ai_result.get("field_type", "text"),
            description=ai_result.get("field_description", f"Auto-created: {ai_result['field_name']}"),
            options=ai_result.get("field_options", [])
        )
        
        if "error" not in field_creation_result:
            print(f"🎉 Field successfully auto-created!")
            ai_result["field_created"] = True
            ai_result["field_id"] = field_creation_result["field"]["id"]
        else:
            print(f"❌ Auto-creation failed: {field_creation_result['error']}")
            ai_result["field_created"] = False
            ai_result["creation_error"] = field_creation_result["error"]
    
    # STEP 5: Post comprehensive comment to Jira
    if JIRA_TOKEN and ai_result.get("comment"):
        jira = JiraAPI(JIRA_BASE_URL, JIRA_TOKEN, JIRA_EMAIL) if 'jira' not in locals() else jira
        
        # Test connection first
        conn_test = jira.test_connection()
        if "error" in conn_test:
            print(f"❌ Cannot connect to Jira: {conn_test['error']}")
        else:
            # Build formatted comment with all results
            status_emoji = "✅" if ai_result.get("status") == "approved" else "⚠️" if ai_result.get("status") == "needs_info" else "❌"
            
            comment_text = f"{ai_result.get('marker', '<!--admin-validation-->')}\n\n"
            comment_text += f"**🤖 AI Admin Validation {status_emoji}**\n\n"
            comment_text += f"**Status:** {ai_result.get('status', 'unknown').title()}\n\n"
            
            # Add duplicate check summary
            if duplicate_check_results and "Checked" in duplicate_check_results:
                comment_text += f"**Duplicate Check:** {duplicate_check_results.split('Checked')[1].split('✅')[0].strip()}\n\n"
            
            # Add field creation result
            if field_creation_result:
                if "error" not in field_creation_result:
                    field_id = field_creation_result["field"]["id"]
                    comment_text += f"**✅ FIELD CREATED AUTOMATICALLY!**\n"
                    comment_text += f"Field ID: `{field_id}`\n"
                    comment_text += f"Field Name: {ai_result.get('field_name')}\n"
                    comment_text += f"Field Type: {ai_result.get('field_type', 'text')}\n"
                    if ai_result.get('field_options'):
                        comment_text += f"Options: {', '.join(ai_result['field_options'])}\n"
                    comment_text += f"\n"
                else:
                    comment_text += f"**❌ Auto-creation attempted but failed:**\n{field_creation_result['error']}\n\n"
            
            comment_text += ai_result['comment']
            
            if ai_result.get("issues"):
                comment_text += f"\n\n**Issues Found:**\n"
                for issue in ai_result["issues"]:
                    comment_text += f"• {issue}\n"
            
            if ai_result.get("suggestions"):
                comment_text += f"\n**Suggestions:**\n"
                for suggestion in ai_result["suggestions"]:
                    comment_text += f"• {suggestion}\n"
            
            # Post the comment
            comment_result = jira.add_comment(issue_key, comment_text)
            
            if "error" in comment_result:
                print(f"❌ Failed to post comment: {comment_result['error']}")
            else:
                print(f"✅ Successfully posted comprehensive admin validation comment!")
    
    return {
        "received": True,
        "action": "admin_validation_auto", 
        "issueKey": issue_key,
        "mode_detected": "admin_validator",
        "validation_status": ai_result.get("status"),
        "field_name": field_name,
        "field_created": ai_result.get("field_created", False),
        "field_id": ai_result.get("field_id"),
        "duplicates_found": len(duplicate_check.get("duplicates", [])) if duplicate_check else "unknown",
        "ai_response": ai_result,
        "creation_result": field_creation_result
    }

def extract_field_details_from_request(summary: str, description: str) -> Dict:
    """Extract field name, type, and options from ticket text"""
    import re
    
    text = f"{summary} {description}".lower()
    print(f"🔍 Analyzing text for field details: '{text[:100]}...'")
    
    # Extract field name
    field_name = ""
    name_patterns = [
        r'create.*?field.*?called["\s]*([^"\'\n,]+)',
        r'field.*?called["\s]*([^"\'\n,]+)', 
        r'new.*?field["\s]*["\']([^"\'\n]+)["\']',
        r'add.*?field["\s]*["\']([^"\'\n]+)["\']',
        r'custom field["\s]*["\']([^"\'\n]+)["\']',
        r'field["\s]*["\']([^"\'\n]+)["\']',
        r'called["\s]*["\']([^"\'\n]+)["\']',
        r'field.*?named["\s]*([^"\'\n,]+)',
        r'create.*?([a-zA-Z][\w\s]{2,30})\s+field'
    ]
    
    for i, pattern in enumerate(name_patterns):
        match = re.search(pattern, text)
        if match:
            field_name = match.group(1).strip().strip('"\'')
            print(f"✅ Pattern {i+1} matched: '{field_name}'")
            if field_name and len(field_name) > 2:
                break
    
    if not field_name:
        print(f"❌ No field name patterns matched")
    
    # Detect field type
    field_type = "text"  # default
    if any(word in text for word in ["select", "dropdown", "list", "options", "choice"]):
        field_type = "select"
        print(f"📋 Detected select field type")
    elif any(word in text for word in ["multiselect", "multiple", "multi-select"]):
        field_type = "multiselect"
    elif any(word in text for word in ["textarea", "text area", "long text", "description"]):
        field_type = "textarea"
    elif any(word in text for word in ["number", "numeric", "integer", "decimal"]):
        field_type = "number"
    elif any(word in text for word in ["date", "calendar"]):
        field_type = "date"
    elif any(word in text for word in ["checkbox", "checkboxes", "check box"]):
        field_type = "checkbox"
    elif any(word in text for word in ["user", "person", "assignee"]):
        field_type = "user"
    
    # Extract options for select fields
    options = []
    if field_type in ["select", "multiselect", "checkbox"]:
        print(f"🎚️  Looking for options since this is a {field_type} field...")
        # Look for option patterns
        option_patterns = [
            r'options?[:\s]+([^.]+)',
            r'choices?[:\s]+([^.]+)',
            r'values?[:\s]+([^.]+)',
            r'with[:\s]+([^.]+)',
            r'including[:\s]+([^.]+)'
        ]
        
        for pattern in option_patterns:
            match = re.search(pattern, text)
            if match:
                options_text = match.group(1).strip()
                print(f"🎯 Found options text: '{options_text}'")
                # Split by common delimiters
                raw_options = re.split(r'[,;/\n]|and|or', options_text)
                options = [opt.strip().strip('"\'') for opt in raw_options if opt.strip() and len(opt.strip()) > 1]
                print(f"📝 Parsed options: {options}")
                break
    
    # Clean up field name (title case, remove extra words)
    if field_name:
        # Stop at common separators that indicate end of field name
        for separator in [' need', ' with', ' for', ' in', ' that', ' which', ' options', ' called']:
            if separator in field_name.lower():
                field_name = field_name[:field_name.lower().find(separator)]
                break
        
        # Remove common unnecessary words
        field_name = field_name.strip()
        field_name = ' '.join(word.capitalize() for word in field_name.split())
        
        # Remove common unnecessary words from the end
        cleanup_words = [" Field", " Custom Field", " New Field"]
        for cleanup in cleanup_words:
            if field_name.endswith(cleanup):
                field_name = field_name[:-len(cleanup)].strip()
        
        # Limit length to reasonable field name (max 50 chars)
        if len(field_name) > 50:
            words = field_name.split()
            field_name = ' '.join(words[:4])  # Take first 4 words max
            
        print(f"🧹 Cleaned field name: '{field_name}'")
    
    result = {
        "field_name": field_name,
        "field_type": field_type,
        "field_options": options[:10],  # Limit to 10 options for safety
        "raw_text": text[:200]  # For debugging
    }
    
    print(f"📋 Final extracted details: {result}")
    return result

def route_to_ai_processor(webhook_data: Dict) -> Dict:
    """Route to appropriate AI processor"""
    issue_key = webhook_data.get("issueKey") or webhook_data.get("issue", {}).get("key")
    if not issue_key:
        return {"error": "No issue key provided"}
    
    print(f"\n🚀 Processing webhook for issue: {issue_key}")
    
    issue_data = build_issue_from_webhook(webhook_data)
    
    if not issue_data.get("fields", {}).get("summary") and JIRA_TOKEN:
        print(f"⚠️  No summary in webhook data, attempting API fetch as fallback...")
        jira = JiraAPI(JIRA_BASE_URL, JIRA_TOKEN, JIRA_EMAIL)
        api_data = jira.get_issue(issue_key)
        
        if "error" not in api_data:
            print(f"✅ Successfully fetched issue data from API")
            issue_data = api_data
        else:
            print(f"❌ API fetch failed: {api_data['error']}")
    
    ai_mode = detect_ai_mode(issue_data)
    ticket_health = analyze_ticket_health(issue_data)
    
    print(f"🤖 Auto-detected mode: {ai_mode} for {issue_key}")
    print(f"📊 Ticket health score: {ticket_health['health_score']}/10")
    
    # Route to admin validation (the one we're testing)
    if ai_mode == "admin_validator":
        print(f"🛡️  Routing to Admin Validation mode...")
        return process_admin_validation_auto(issue_data, ticket_health)
    else:
        print(f"ℹ️  Would route to {ai_mode} mode (not implemented in this fix)")
        return {"received": True, "mode_detected": ai_mode, "note": "Other modes not implemented in this fix"}

# ========================= BACKGROUND WORKER =========================

def worker_loop():
    """Background worker processes jobs"""
    while True:
        try:
            job = jobs.get(timeout=1)
            result = route_to_ai_processor(job)
            jobs.task_done()
        except queue.Empty:
            continue
        except Exception as e:
            print(f"❌ Worker error: {type(e).__name__}: {e}")
            jobs.task_done()
            time.sleep(0.1)

threading.Thread(target=worker_loop, daemon=True).start()

# ========================= WEBHOOK ENDPOINT =========================

@app.post("/jira-hook")
async def jira_hook(request: Request):
    """Main webhook endpoint with better data handling"""
    
    # Verify secret
    provided_secret = request.headers.get("x-webhook-secret", "")
    if not hmac.compare_digest(provided_secret, SECRET):
        print(f"❌ Invalid secret provided: {provided_secret[:10]}...")
        raise HTTPException(status_code=401, detail="Invalid secret")
    
    print(f"✅ Valid secret provided")
    
    try:
        # Get raw body for debugging
        raw_body = await request.body()
        print(f"📦 Raw body preview: {raw_body[:300]}...")
        
        # Parse JSON
        body = json.loads(raw_body.decode('utf-8'))
        print(f"📋 Parsed body keys: {list(body.keys())}")
        
        # Extract issue key with multiple fallbacks
        issue_key = None
        issue_data = {}
        
        # Method 1: Direct issueKey
        if "issueKey" in body:
            issue_key = body["issueKey"]
            print(f"🔑 Issue key from issueKey: {issue_key}")
        
        # Method 2: From full issue object
        if "issue" in body and isinstance(body["issue"], dict):
            issue_data = body["issue"]
            if "key" in issue_data:
                issue_key = issue_data["key"]
                print(f"🔑 Issue key from issue.key: {issue_key}")
        
        if not issue_key:
            print(f"❌ No issue key found in webhook data")
            raise HTTPException(status_code=400, detail="No issue key found")
        
        # Build normalized data that works with your existing processor
        normalized_data = {
            "issueKey": issue_key,
            "issue": issue_data if issue_data else {},
            "eventType": body.get("webhookEvent", "unknown"),
            "ruleId": body.get("ruleId", ""),
            "timestamp": body.get("timestamp", ""),
            "raw_data": body
        }
        
        # Extract summary and description for backwards compatibility
        if issue_data and "fields" in issue_data:
            fields = issue_data["fields"]
            normalized_data["summary"] = fields.get("summary", "")
            
            # Handle description (might be complex Atlassian Document Format)
            description = ""
            desc_obj = fields.get("description")
            if desc_obj and isinstance(desc_obj, dict):
                content = desc_obj.get("content", [])
                for block in content:
                    if block.get("type") == "paragraph":
                        for item in block.get("content", []):
                            if item.get("type") == "text":
                                description += item.get("text", "")
            normalized_data["description"] = description
            
            # Extract issue type
            issuetype = fields.get("issuetype", {})
            normalized_data["issueType"] = issuetype.get("name", "")
        else:
            # Fallback to direct fields if available
            normalized_data["summary"] = body.get("summary", "")
            normalized_data["description"] = body.get("description", "")
            normalized_data["issueType"] = body.get("issueType", "")
        
        print(f"📨 Processed webhook for issue: {issue_key}")
        print(f"📝 Summary: {normalized_data['summary'][:50]}...")
        
    except json.JSONDecodeError as e:
        print(f"❌ JSON decode error: {e}")
        print(f"Raw body: {raw_body}")
        raise HTTPException(status_code=400, detail=f"Invalid JSON: {str(e)}")
    except Exception as e:
        print(f"❌ Webhook processing error: {type(e).__name__}: {e}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=400, detail=f"Processing error: {str(e)}")
    
    # Queue for processing
    jobs.put(normalized_data)
    print(f"📋 Job queued for background processing (queue size: {jobs.qsize()})")
    
    return {
        "received": True,
        "issueKey": issue_key,
        "queued": True,
        "timestamp": datetime.now().isoformat()
    }

@app.get("/health")
async def health_check():
    """Health check endpoint"""
    return {
        "status": "healthy",
        "queue_size": jobs.qsize(),
        "model": MODEL,
        "jira_configured": bool(JIRA_TOKEN),
        "timestamp": datetime.now().isoformat()
    }

@app.get("/debug-extraction")
async def debug_extraction():
    """Debug field extraction"""
    summary = "Create custom field called Banana Ripeness Level"
    description = "Need a select list with Unripe, Ripe, Overripe options for our fruit tracking project"
    
    result = extract_field_details_from_request(summary, description)
    return result

@app.get("/test-ollama")
async def test_ollama():
    """Test Ollama connection and speed"""
    try:
        start_time = time.time()
        
        # Simple test prompt
        response = requests.post(OLLAMA_URL, json={
            "model": MODEL,
            "prompt": "Say 'OK' in JSON format: {\"status\": \"OK\"}",
            "stream": False,
            "options": {
                "num_predict": 50
            }
        }, timeout=30)
        
        elapsed = time.time() - start_time
        
        if response.status_code == 200:
            result = response.json()
            return {
                "status": "success",
                "model": MODEL,
                "response_time": f"{elapsed:.2f}s",
                "response": result.get("response", "")[:200]
            }
        else:
            return {
                "status": "error", 
                "error": f"HTTP {response.status_code}",
                "response_time": f"{elapsed:.2f}s"
            }
            
    except requests.exceptions.Timeout:
        return {
            "status": "timeout",
            "error": "Ollama took longer than 30s to respond",
            "suggestion": "Try a smaller/faster model"
        }
    except Exception as e:
        return {
            "status": "error",
            "error": str(e),
            "suggestion": "Check if Ollama is running: ollama serve"
        }
