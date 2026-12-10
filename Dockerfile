FROM python:3.12-slim
WORKDIR /srv
ENV PVA_PLAYER_URL=https://q53030-droid.github.io/pva-verifier-mcp/
RUN pip install --no-cache-dir mcp==1.30.0
COPY app.py engine.py graph.py workers.py builder_mcp.py strict_json.py ./
COPY puzzle_build.py puzzle_solver.py puzzle_service.py puzzle_render.py puzzle_player.html puzzle_demo.json ./
USER 65534:65534
EXPOSE 8000
CMD ["python", "builder_mcp.py"]
