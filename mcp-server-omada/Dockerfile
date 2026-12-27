FROM python:3.12-slim

# Fixed so the Ansible role can give this user its secret files.
RUN groupadd -g 8853 mcp && useradd -u 8853 -g mcp -d /app -s /sbin/nologin mcp

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py .

USER mcp

EXPOSE 8853

CMD ["python", "server.py"]
