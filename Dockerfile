FROM python:3.12-slim
WORKDIR /srv
ENV PVA_PLAYER_URL=https://q53030-droid.github.io/pva-verifier-mcp/
ENV PVA_STATE_DB=/var/lib/pva/requests.sqlite3
ENV HOME=/var/lib/pva-browser
RUN apt-get update && apt-get install -y --no-install-recommends chromium && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir mcp==1.30.0
COPY app.py engine.py graph.py workers.py builder_mcp.py strict_json.py ./
COPY puzzle_build.py puzzle_solver.py puzzle_service.py puzzle_render.py puzzle_player.html puzzle_demo.json ./
COPY production*.py production_home.html poll_*.py poll_page.html ./
COPY dynamic_*.py portable_*.py portable_app.html ./
RUN install -d -m 700 -o 65534 -g 65534 /var/lib/pva /var/lib/pva-browser
USER 65534:65534
EXPOSE 8000
CMD ["python", "builder_mcp.py"]
