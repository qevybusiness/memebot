# Optional. Not needed for normal use: "python run.py" is enough.
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
EXPOSE 8787
# Inside a container the dashboard must listen on 0.0.0.0, so DASHBOARD_PASSWORD is required.
CMD ["python", "run.py"]
