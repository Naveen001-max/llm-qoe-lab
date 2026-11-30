$ErrorActionPreference = "Stop"
Write-Host "[1/8] Compose configuration validation"
docker compose --env-file .env.production config -q
Write-Host "[2/8] Service health"
docker compose --env-file .env.production ps
Write-Host "[3/8] API readiness"
docker compose --env-file .env.production exec -T api python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/health/ready').read().decode())"
Write-Host "[4/8] Gateway controller health (no credential is printed)"
docker compose --env-file .env.production exec -T gateway python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8090/health').read().decode())"
Write-Host "[5/8] Ollama model inventory (model names and digests only)"
docker compose --env-file .env.production exec -T ollama ollama list
Write-Host "[6/8] Gateway qdisc status"
docker compose --env-file .env.production exec -T gateway python -c "import urllib.request,json,os,pathlib; t=pathlib.Path('/run/gateway-token/token').read_text().strip(); r=urllib.request.Request('http://127.0.0.1:8090/status',headers={'Authorization':'Bearer '+t}); d=json.load(urllib.request.urlopen(r)); print(json.dumps({'target_interfaces':d.get('target_interfaces'),'qdisc_counters':d.get('qdisc_counters')},indent=2))"
Write-Host "[7/8] Verify the local routed inference path"
docker compose --env-file .env.production exec -T gateway sh /opt/qoe-gateway/verify_local_path.sh
Write-Host "[8/8] Complete. Run the repeated calibration with: docker compose --env-file .env.production exec gateway python /opt/qoe-gateway/run_full_calibration.py --repeats 10"
