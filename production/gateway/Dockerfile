FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends iproute2 iptables iputils-ping iperf3 curl ca-certificates openssl tcpdump tshark \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir fastapi==0.115.12 uvicorn[standard]==0.34.0 pydantic==2.10.6
WORKDIR /opt/qoe-gateway
COPY agent.py ./agent.py
COPY entrypoint.sh ./entrypoint.sh
COPY run_full_calibration.py ./run_full_calibration.py
COPY verify_local_path.sh ./verify_local_path.sh
COPY capture_local_chatbot.sh ./capture_local_chatbot.sh
RUN chmod 0755 ./entrypoint.sh
EXPOSE 8090
ENTRYPOINT ["/opt/qoe-gateway/entrypoint.sh"]
