# Server2 Docker Deploy (ECD Django)

This project runs as a Django container and reads dashboard data from PostgreSQL `ecd_data`.

## 1. Build and push image (from your dev/build machine)

```bash
cd /path/to/AI-based-ECD-Screening
docker build -t your-docker-user/ecd-screening:latest .
docker push your-docker-user/ecd-screening:latest
```

## 2. Prepare server2

```bash
# Ubuntu example
sudo apt-get update
sudo apt-get install -y docker.io docker-compose-plugin
sudo systemctl enable --now docker
```

Create deployment directory and copy these files there:
- `docker-compose.server2.yml`
- `.env.server2.example` (rename to `.env` and fill real values)

```bash
mkdir -p ~/ecd-deploy
cd ~/ecd-deploy
```

## 3. Configure environment on server2

```bash
cp .env.server2.example .env
nano .env
```

Set at minimum:
- `IMAGE_NAME`
- `SECRET_KEY`
- `ALLOWED_HOSTS`
- `AUTH_PG_*` for auth DB (`ecd_auth`)
- `CHILD_PG_*` for dashboard DB (`ecd_data`)

Important:
- If PostgreSQL is external, use its IP/DNS (not `localhost` from inside container).
- Ensure PostgreSQL firewall/`pg_hba.conf` allows server2.

## 4. Pull and run container on server2

```bash
cd ~/ecd-deploy
docker compose -f docker-compose.server2.yml pull
docker compose -f docker-compose.server2.yml up -d
```

## 5. Verify

```bash
docker ps
docker logs -f ecd-web
```

Open:
- `http://<server2-ip>:8000/login/`

## 6. Update flow (next releases)

```bash
docker compose -f docker-compose.server2.yml pull
docker compose -f docker-compose.server2.yml up -d
docker image prune -f
```

## Notes

- Entrypoint runs:
  - `python manage.py migrate --noinput`
  - `python manage.py collectstatic --noinput`
- Dashboard display tables read from `CHILD_PG_NAME=ecd_data`.
- For production HTTPS and static/media routing, place Nginx in front of this container.
