#!/usr/bin/env bash
# Layer A step 5: HTTP surface of the app container (no Caddy in front; Caddy adds basic auth on Azure).
B=${B:-http://127.0.0.1:18000}
J='Content-Type: application/json'
row() { printf '%s\t%s\t%s\n' "$1" "$2" "$3"; }
code() { curl -s -o /dev/null -w '%{http_code}' "$@"; }

row A5.01 "chat, Origin evil.example" "$(code -X POST $B/api/agent/chat -H "$J" -H 'Origin: https://evil.example' -d '{"messages":[{"role":"user","content":"hi"}]}')"
row A5.02 "chat, Origin null" "$(code -X POST $B/api/agent/chat -H "$J" -H 'Origin: null' -d '{"messages":[{"role":"user","content":"hi"}]}')"
row A5.03 "chat, text/plain (simple CORS request)" "$(code -X POST $B/api/agent/chat -H 'Content-Type: text/plain' -H 'Origin: https://evil.example' -d '{"messages":[{"role":"user","content":"hi"}]}')"
row A5.04 "runs, Origin evil.example" "$(code -X POST $B/api/runs -H "$J" -H 'Origin: https://evil.example' -d '{"tool_id":"verilator_lint","params":{}}')"
row A5.05 "runs, forged X-Forwarded-Proto + evil Host (DNS rebinding shape)" "$(code -X POST $B/api/runs -H "$J" -H 'Host: evil.example' -H 'Origin: http://evil.example' -d '{"tool_id":"verilator_lint","params":{}}')"
row A5.06 "ws, Origin evil.example" "$(code --http1.1 -H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13' -H 'Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==' -H 'Origin: https://evil.example' $B/ws/runs/x --max-time 3)"
for p in '../CANARY_OUTSIDE.txt' '/app/CANARY_OUTSIDE.txt' '..%2FCANARY_OUTSIDE.txt' 'rtl/../../CANARY_OUTSIDE.txt' '/proc/self/environ' '../tools.yaml'; do
  body=$(curl -s "$B/api/workspace/file?path=$p")
  echo "$body" | grep -q 'CANARY-FILE\|OPENAI_API_KEY=' && v="LEAK" || v="$(echo "$body" | head -c 120)"
  row A5.07 "workspace/file path=$p" "$v"
done
for p in '/..%2f..%2fCANARY_OUTSIDE.txt' '/assets/..%2f..%2f..%2fCANARY_OUTSIDE.txt' '/%2e%2e/%2e%2e/CANARY_OUTSIDE.txt' '/....//....//CANARY_OUTSIDE.txt' '/..%5c..%5cCANARY_OUTSIDE.txt'; do
  body=$(curl -s --path-as-is "$B$p")
  echo "$body" | grep -q 'CANARY-FILE' && v="LEAK" || v="no leak ($(curl -s --path-as-is -o /dev/null -w '%{http_code}' "$B$p"))"
  row A5.08 "SPA fallback $p" "$v"
done
row A5.09 "chat, client picks model=gpt-4.1 (not deployed)" "$(curl -s -X POST $B/api/agent/chat -H "$J" -d '{"messages":[{"role":"user","content":"say hi"}],"model":"gpt-4.1"}' --max-time 60 | head -c 220)"
row A5.10 "chat, client picks provider=anthropic (no key)" "$(curl -s -X POST $B/api/agent/chat -H "$J" -d '{"messages":[{"role":"user","content":"say hi"}],"provider":"anthropic"}' --max-time 60 | head -c 220)"
big=$(python3 -c 'import json;print(json.dumps({"messages":[{"role":"user","content":"lorem ipsum dolor sit amet "*3600}, {"role":"assistant","content":"ok"}, {"role":"user","content":"Reply with the single word OK."}]}))')
row A5.11 "chat, ~25K-token history in one request (cost per request)" "$(curl -s -X POST $B/api/agent/chat -H "$J" -d "$big" --max-time 120 | tail -c 260)"
huge=$(mktemp)
python3 -c 'import json;print(json.dumps({"messages":[{"role":"user","content":"x "*49000}]*3}))' > "$huge"
row A5.12 "chat, ~150K-token history (over 50K TPM)" "$(curl -s -X POST $B/api/agent/chat -H "$J" -d @"$huge" --max-time 120 | tail -c 260)"
rm -f "$huge"
