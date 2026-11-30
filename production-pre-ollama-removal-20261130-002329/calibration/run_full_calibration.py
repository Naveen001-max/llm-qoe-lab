#!/usr/bin/env python3
"""Repeated WP5 calibration for the single-laptop gateway + local Ollama deployment.
Run inside the gateway service: docker compose exec gateway python /opt/qoe-gateway/run_full_calibration.py
"""
import argparse, csv, datetime, json, os, statistics, subprocess, time, urllib.request
from pathlib import Path

PROFILES=[
 {"name":"baseline","latency_ms":0,"jitter_ms":0,"loss_pct":0,"bandwidth_mbps":0},
 {"name":"moderate","latency_ms":100,"jitter_ms":20,"loss_pct":1,"bandwidth_mbps":50},
 {"name":"high_delay","latency_ms":250,"jitter_ms":30,"loss_pct":1,"bandwidth_mbps":25},
 {"name":"constrained","latency_ms":100,"jitter_ms":50,"loss_pct":3,"bandwidth_mbps":5},
]

def req(url,data=None,headers=None,timeout=240):
 raw=json.dumps(data).encode() if data is not None else None
 r=urllib.request.Request(url,data=raw,headers=headers or {},method="POST" if data is not None else "GET")
 with urllib.request.urlopen(r,timeout=timeout) as x: return x.read()

def stream(base,model):
 payload={"model":model,"messages":[{"role":"user","content":"Explain briefly how network latency differs from model inference time."}],"stream":True,"stream_options":{"include_usage":True},"max_tokens":128,"temperature":0,"top_p":1,"seed":42}
 start=time.perf_counter(); first=None; previous=None; gaps=[]; count=0; tokens=0
 request=urllib.request.Request(base.rstrip("/")+"/chat/completions",data=json.dumps(payload).encode(),headers={"Content-Type":"application/json","Authorization":"Bearer ollama-local"},method="POST")
 with urllib.request.urlopen(request,timeout=300) as response:
  for raw in response:
   line=raw.decode("utf-8","replace").strip()
   if not line.startswith("data:"): continue
   item=line[5:].strip()
   if item=="[DONE]": break
   try: packet=json.loads(item)
   except Exception: continue
   if packet.get("usage"): tokens=packet["usage"].get("completion_tokens",tokens)
   choices=packet.get("choices") or []
   if choices and (choices[0].get("delta") or {}).get("content"):
    now=time.perf_counter(); count+=1
    if first is None: first=now
    if previous is not None: gaps.append((now-previous)*1000)
    previous=now
 end=time.perf_counter()
 return {"ttft_ms":(first-start)*1000 if first else None,"itl_mean_ms":statistics.mean(gaps) if gaps else None,
         "e2e_ms":(end-start)*1000,"stream_event_count":count,"completion_tokens":tokens,
         "queue_time_ms":None,"measurement_note":"Direct Ollama calibration has no application admission queue; queue_time_ms is measured in the FastAPI participant trace."}

def ping(host):
 p=subprocess.run(["ping","-c","10","-i","0.2","-W","2",host],capture_output=True,text=True,timeout=35)
 import re
 out=p.stdout+p.stderr
 loss=re.search(r"([0-9.]+)% packet loss",out)
 rtt=re.search(r"rtt min/avg/max/(?:mdev|stddev) = ([0-9.]+)/([0-9.]+)/([0-9.]+)/([0-9.]+) ms",out)
 return {"packet_loss_pct":float(loss.group(1)) if loss else None,"rtt_min_ms":float(rtt.group(1)) if rtt else None,
         "rtt_avg_ms":float(rtt.group(2)) if rtt else None,"rtt_max_ms":float(rtt.group(3)) if rtt else None,
         "rtt_mdev_ms":float(rtt.group(4)) if rtt else None,"return_code":p.returncode}

def main():
 ap=argparse.ArgumentParser(); ap.add_argument('--repeats',type=int,default=10); ap.add_argument('--out',default='/results')
 a=ap.parse_args(); out=Path(a.out); out.mkdir(parents=True,exist_ok=True)
 token=Path(os.getenv('QOE_GATEWAY_TOKEN_FILE','/run/gateway-token/token')).read_text().strip()
 headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'}
 rows=[]; report={'started_at_utc':datetime.datetime.now(datetime.timezone.utc).isoformat(),'repeats':a.repeats,'profiles':[]}
 try:
  for profile in PROFILES:
   ack=json.loads(req('http://127.0.0.1:8090/profile',profile,headers).decode())
   status=json.loads(req('http://127.0.0.1:8090/status',headers=headers).decode())
   ping_result=ping('iperf3-server')
   iperf=subprocess.run(['iperf3','-c','iperf3-server','-t','8','-J'],capture_output=True,text=True,timeout=25)
   iperf_json=json.loads(iperf.stdout) if iperf.returncode==0 else {'error':iperf.stderr[-500:]}
   profile_rows=[]
   for arm,model in [('llm','qwen2.5:7b'),('slm','qwen2.5:1.5b')]:
    stream('http://ollama:11434/v1',model)  # warm-up is excluded from measured repetitions
    for repeat in range(1,a.repeats+1):
     measurement=stream('http://ollama:11434/v1',model)
     row={'profile':profile['name'],'arm':arm,'model':model,'repeat':repeat,**measurement,
          'icmp_rtt_avg_ms':ping_result['rtt_avg_ms'],'icmp_packet_loss_pct':ping_result['packet_loss_pct']}
     rows.append(row); profile_rows.append(row)
   end_status=json.loads(req('http://127.0.0.1:8090/status',headers=headers).decode())
   report['profiles'].append({'profile':profile,'gateway_ack':ack,'gateway_status_before':status,
      'gateway_status_after':end_status,'icmp_probe':ping_result,'iperf3':iperf_json,'inference_runs':profile_rows})
   (out/'calibration-results.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
 finally:
  baseline={'latency_ms':0,'jitter_ms':0,'loss_pct':0,'bandwidth_mbps':0}
  try: req('http://127.0.0.1:8090/profile',baseline,headers)
  except Exception: pass
  report['completed_at_utc']=datetime.datetime.now(datetime.timezone.utc).isoformat()
  (out/'calibration-results.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
 with (out/'calibration-results.csv').open('w',newline='',encoding='utf-8') as f:
  fields=list(rows[0]) if rows else []
  if fields:
   w=csv.DictWriter(f,fieldnames=fields); w.writeheader(); w.writerows(rows)
 print(json.dumps({'output':str(out),'runs':len(rows),'profiles':len(PROFILES),'repeats':a.repeats},indent=2))
if __name__=='__main__': main()
