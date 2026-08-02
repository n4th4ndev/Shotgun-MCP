module.exports = {
  apps: [
    {
      name: "shotgun-mcp",
      cwd: "/root/shotgun-mcp",
      script: "venv/bin/python",
      args: "server.py",
      env: { PYTHONUNBUFFERED: "1" },
      autorestart: true,
      max_restarts: 20,
    },
  ],
};
