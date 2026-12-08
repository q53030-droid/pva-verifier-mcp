FROM python:3.12-slim
WORKDIR /srv
RUN pip install --no-cache-dir mcp==1.30.0
COPY app.py engine.py graph.py workers.py builder_mcp.py strict_json.py ./
USER 65534:65534
EXPOSE 8000
CMD ["python", "builder_mcp.py"]
