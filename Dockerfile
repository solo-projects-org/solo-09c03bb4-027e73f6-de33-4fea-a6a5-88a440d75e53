FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    CENSUS_DATA_DIR=/app/data \
    PORT=8000 \
    TZ=Asia/Shanghai

WORKDIR /app

# 时区数据（SQLite localtime 报送时间按北京时间展示）
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && ln -snf /usr/share/zoneinfo/$TZ /etc/localtime \
    && echo $TZ > /etc/timezone \
    && rm -rf /var/lib/apt/lists/*

# 先装依赖（利用层缓存）
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 复制应用代码与随包样例
COPY app ./app
COPY run.py ./run.py
COPY samples ./samples

# 数据目录（SQLite 库 + WAL），Compose 中挂载命名卷
RUN mkdir -p /app/data

EXPOSE 8000

# 容器内健康检查（slim 镜像不带 curl，用标准库）
HEALTHCHECK --interval=10s --timeout=8s --start-period=6s --retries=5 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=5); sys.exit(0 if r.status==200 else 1)"

# 2 个 worker + 线程；核查在后台线程执行并把结论写入共享 SQLite，
# 轮询/下载即使落到另一个 worker 也能读到已提交结论。
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "2", "--threads", "4", "--timeout", "120", "--access-logfile", "-", "--error-logfile", "-", "run:app"]
