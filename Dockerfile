# syntax=docker/dockerfile:1

FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai \
    AUTOPILOT_DATA_DIR=/app/data \
    AUTOPILOT_KNOWLEDGE_DIR=/app/knowledge

WORKDIR /app

# 依赖先装（分层缓存：改代码不用重装包）
# 国内网络可用：docker build --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple
ARG PIP_INDEX_URL=https://pypi.org/simple
COPY requirements.txt .
RUN pip install --no-cache-dir -i ${PIP_INDEX_URL} -r requirements.txt

COPY app ./app
COPY knowledge ./knowledge
COPY docs ./docs

# 运行期目录。data 会挂卷，所以这里只建目录并把属主给运行用户；
# 挂载后若宿主目录属主不是 10001，启动脚本会用 root 修一次再降权（见 entrypoint.sh）。
RUN mkdir -p /app/data/backups /app/data/miot_spec /app/knowledge/learned \
 && useradd -r -u 10001 -m autopilot \
 && chown -R autopilot:autopilot /app

COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

EXPOSE 8788

# 健康检查跟着端口走，否则改了 AUTOPILOT_PORT 容器永远是 unhealthy
HEALTHCHECK --interval=60s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import os,urllib.request,sys; p=os.environ.get('AUTOPILOT_PORT') or '8788'; op=urllib.request.build_opener(urllib.request.ProxyHandler({})); sys.exit(0 if op.open(f'http://127.0.0.1:{p}/healthz', timeout=4).status==200 else 1)"

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
# 端口可配：AUTOPILOT_PORT（默认 8788）
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port \"${AUTOPILOT_PORT:-8788}\" --log-level info"]
