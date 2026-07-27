# Docker Image Publish Plan

> **For Hermes:** Execute task-by-task.

**Goal:** Publish the bot as a public Docker image on GHCR so users can `docker compose up` without building.

**Architecture:** Multi-stage: tag local build → push to GHCR (free, private repos OK) → provide consumer `docker-compose.yml` that pulls the image. Optional GitHub Action for auto-build on push.

**Tech Stack:** Docker, GitHub Container Registry (ghcr.io), GitHub Actions

---

## Pre-requisites

- [x] Repo is on GitHub (`Soon156/discord-bot-ip` → rename to `minecraft-discord-bot`)
- [x] Dockerfile and docker-compose.yml exist and work
- [ ] Decide: **GHCR** (free, tied to repo) or **Docker Hub** (public, `docker pull soon156/minecraft-discord-bot`)

This plan targets **GHCR** (no account setup needed, built into GitHub).

---

### Task 1: Rename the repo on GitHub

**Objective:** Rename `discord-bot-ip` to `minecraft-discord-bot` so the GHCR image URL makes sense.

**Steps:**

1. Go to https://github.com/Soon156/discord-bot-ip/settings
2. Rename to `minecraft-discord-bot`
3. Update local remote:
   ```bash
   cd ~/Developer/discordbot
   git remote set-url origin https://github.com/Soon156/minecraft-discord-bot.git
   ```

---

### Task 2: Add OCI labels to Dockerfile

**Objective:** Add standard open-container labels for discoverability on GHCR.

**Modify:** `Dockerfile`

Add after the `FROM` line:

```dockerfile
LABEL org.opencontainers.image.source="https://github.com/Soon156/minecraft-discord-bot"
LABEL org.opencontainers.image.description="Discord bot for managing Minecraft servers in Docker — start, stop, status, player counts, auto-shutdown"
LABEL org.opencontainers.image.licenses="MIT"
```

---

### Task 3: Build and tag the image for GHCR

```bash
cd ~/Developer/discordbot

# Build
docker build -t ghcr.io/soon156/minecraft-discord-bot:latest .

# Verify
docker run --rm ghcr.io/soon156/minecraft-discord-bot:latest python -c "print('OK')"
```

Expected: `OK`

---

### Task 4: Push to GHCR

1. Create a GitHub Personal Access Token (classic) at https://github.com/settings/tokens with `write:packages` scope.

2. Login and push:
   ```bash
   echo "YOUR_TOKEN" | docker login ghcr.io -u Soon156 --password-stdin
   docker push ghcr.io/soon156/minecraft-discord-bot:latest
   ```

3. Make the package public:
   - Go to https://github.com/Soon156?tab=packages
   - Click `minecraft-discord-bot` → Package Settings → Change Visibility → Public

---

### Task 5: Create consumer docker-compose.yml

**Objective:** Give users a one-file setup that pulls the image — no build needed.

**Create:** `docker-compose.consumer.yml` (or update README with inline example)

```yaml
services:
  minecraft-discord-bot:
    image: ghcr.io/soon156/minecraft-discord-bot:latest
    container_name: minecraft-discord-bot
    restart: unless-stopped
    env_file:
      - .env
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
    extra_hosts:
      - "host.docker.internal:host-gateway"
```

User just needs:
```bash
cp .env.example .env
# edit .env with their token, channel, servers
docker compose -f docker-compose.consumer.yml up -d
```

---

### Task 6: Update README with Docker pull instructions

Add a "Quick Start (Docker Image)" section before the existing "Setup":

```markdown
## Quick Start (Docker Image)

```bash
# 1. Create your config
cp .env.example .env
# edit .env — set DISCORD_TOKEN, NOTIFY_CHANNEL_ID, SERVERS

# 2. Pull and run
docker compose -f docker-compose.consumer.yml up -d
```

That's it. The image is pulled from GHCR automatically.
```

---

### Task 7: (Optional) GitHub Actions auto-build

**Create:** `.github/workflows/docker-publish.yml`

```yaml
name: Publish Docker Image

on:
  push:
    branches: [main]
    tags: ["v*"]

jobs:
  build-and-push:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      packages: write

    steps:
      - uses: actions/checkout@v4

      - name: Log in to GHCR
        uses: docker/login-action@v3
        with:
          registry: ghcr.io
          username: ${{ github.actor }}
          password: ${{ secrets.GITHUB_TOKEN }}

      - name: Build and push
        uses: docker/build-push-action@v6
        with:
          push: true
          tags: |
            ghcr.io/${{ github.repository }}:latest
            ghcr.io/${{ github.repository }}:${{ github.sha }}
```

Push to main → image auto-publishes. No manual steps after first setup.

---

### Task 8: Commit everything and push

```bash
git add Dockerfile docker-compose.consumer.yml README.md .github/workflows/docker-publish.yml
git commit -m "feat: add Docker publish support (GHCR + consumer compose)"
git push
```

---

## Verification

After push, a user can:

```bash
git clone https://github.com/Soon156/minecraft-discord-bot.git
cd minecraft-discord-bot
cp .env.example .env
# edit .env
docker compose -f docker-compose.consumer.yml up -d
```

And the bot runs with zero build step.
