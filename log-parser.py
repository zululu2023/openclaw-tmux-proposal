import sys, json, re
from datetime import datetime

PATTERNS = {
    "milestone": r"(completed|done|finished)",
    "error":     r"(error|failed|exception)",
    "conflict":  r"(conflict|collision|overlap)",
    "waiting":   r"(waiting|blocked|pending)",
}

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    for level, pattern in PATTERNS.items():
        if re.search(pattern, line, re.IGNORECASE):
            event = {
                "timestamp": datetime.utcnow().isoformat(),
                "agent":     "claude-code",
                "level":     level,
                "message":   line
            }
            print(json.dumps(event), flush=True)
            break
