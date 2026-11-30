$ErrorActionPreference = "Stop"
Write-Host "[1/7] Compose configuration validation"
docker compose --env-file .env.production config -q
Write-Host "[2/7] Service health"
docker compose --env-file .env.production ps
Write-Host "[3/7] API readiness"
docker compose --env-file .env.production exec -T api python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/health/ready').read().decode())"
Write-Host "[4/7] Gateway controller health (no credential is printed)"
docker compose --env-file .env.production exec -T gateway python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8090/health').read().decode())"
Write-Host "[5/7] Gateway qdisc status"
docker compose --env-file .env.production exec -T gateway python -c "import urllib.request,json,pathlib; t=pathlib.Path('/run/gateway-token/token').read_text().strip(); r=urllib.request.Request('http://127.0.0.1:8090/status',headers={'Authorization':'Bearer '+t}); d=json.load(urllib.request.urlopen(r)); print(json.dumps({'target_interfaces':d.get('target_interfaces'),'qdisc_counters':d.get('qdisc_counters')},indent=2))"
Write-Host "[6/7] Verify the local routed application path"
docker compose --env-file .env.production exec -T gateway sh /opt/qoe-gateway/verify_local_path.sh
Write-Host "[7/7] Complete. Run network calibration with: docker compose --env-file .env.production exec gateway python /opt/qoe-gateway/run_full_calibration.py --repeats 10"
