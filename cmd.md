cloudflared tunnel run --token eyJhIjoiMDM2YmE5MGE2ZGMwOTQyYTk1NTFhYjZjYmI3ZDJhNmQiLCJ0IjoiNzQ3ODI5NWQtOGJhNi00ZWU3LWFlODktZTZkOTYzYjkyNTA3IiwicyI6Ik5HSmpOalF5TTJNdFpXSTJaUzAwWldObUxXSTJNelV0TWpoa00yRmxZbVV6TkRjMyJ9

source .venv/bin/activate
PYTHONPATH=src python3 -m station.run_station --signin --app

python3 scripts/llm_history.py fs/508/model/be25c1e999a84fecbd1ad191294288ee/anya/llm_history.jsonl

lsof -nP -iTCP:8880 -sTCP:LISTEN
lsof -nP -iUDP:8880
ps -p pid -o pid,ppid,user,lstart,command