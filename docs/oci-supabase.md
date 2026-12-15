# Hosting Job Radar on Oracle Cloud Infrastructure (OCI) + Supabase PostgreSQL

This guide walks through deploying Job Radar in Docker on an OCI Compute Instance while storing all job, company, and application data in Supabase PostgreSQL and persisting uploaded resumes and `config.yaml` on the compute instance.

---

## Step 1: Get the Supabase PostgreSQL Connection String

1. Open your project in the [Supabase Dashboard](https://supabase.com/dashboard).
2. Click **Connect** (top bar) or go to **Project Settings → Database → Connection string → URI**.
3. **Important for OCI networking**: Most default OCI VCN subnets only assign IPv4 addresses, while Supabase's *Direct* host (`db.<ref>.supabase.co:5432`) uses IPv6 unless you pay for the IPv4 add-on.
   - Select **Session pooler** (or **Transaction pooler**) — both provide an **IPv4** endpoint like:
     ```text
     postgresql://postgres.<project-ref>:<DB-PASSWORD>@aws-0-<region>.pooler.supabase.com:5432/postgres
     ```
     (or port `6543` for Transaction pooler; Job Radar disables prepared statements automatically so both `5432` and `6543` work).
4. Replace `[YOUR-PASSWORD]` with your Supabase database password (URL-encode special characters like `@`, `#`, `%` if your password contains them).
5. You do **not** need to create tables manually — Job Radar runs `CREATE TABLE IF NOT EXISTS` automatically on startup (`jobs`, `applications`, `application_events`, `companies`, `crawls`, `boards`, `board_speed`, `runs`, `spend`).

---

## Step 2: Provision & Open Firewall on OCI Compute

1. In OCI Console → **Compute → Instances → Create Instance**:
   - **Image**: Ubuntu 22.04 / 24.04 (or Oracle Linux 8/9).
   - **Shape**: Always Free **VM.Standard.A1.Flex** (ARM64) or **VM.Standard.E2.1.Micro** (x86_64). Both are supported by the multi-arch `Dockerfile`.
2. **Allow outbound & inbound traffic in OCI VCN Security List**:
   - Go to your instance's **Subnet → Security List**:
     - **Egress Rules**: Ensure `0.0.0.0/0` (All Protocols) is allowed so the container can reach Supabase (`5432`/`6543`), job boards, and LLM/SMTP APIs.
     - **Ingress Rules**: Add TCP port `8765` (direct) or `80`/`443` (if using Nginx) from `0.0.0.0/0` (or your own IP).
3. **Open the OS firewall inside the OCI VM** (OCI Ubuntu images ship with `iptables` rules blocking non-SSH ports even when `ufw` is inactive):
   ```bash
   sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 8765 -j ACCEPT
   sudo netfilter-persistent save || sudo iptables-save | sudo tee /etc/iptables/rules.v4 >/dev/null
   # (If using Nginx on port 80/443, open 80 and 443 instead)
   ```

---

## Step 3: Install Docker on the OCI Instance

On Ubuntu:
```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl git
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker "$USER"
newgrp docker
```

---

## Step 4: Configure & Launch Job Radar with Docker

```bash
git clone <your-repo-url> ~/jobradar
cd ~/jobradar

mkdir -p resumes
cp config.example.yaml config.yaml
cp .env.example .env
```

Edit `.env` with your Supabase URI and keys:
```dotenv
DATABASE_URL=postgresql://postgres.<project-ref>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres
GROQ_API_KEY=gsk_...
JOBRADAR_SMTP_PASSWORD=...
JOBRADAR_HOST=0.0.0.0
JOBRADAR_PORT=8765
```

Start the container:
```bash
docker compose up -d --build
docker compose logs -f
```

### Verify OCI → Supabase Connection

1. Check the startup logs (`docker compose logs -f`) for any connection errors.
2. Open `http://<OCI-PUBLIC-IP>:8765/` in your browser.
3. Click **Resume & Config** in the top bar:
   - Confirm the badge in the top-right of the modal reads **`Supabase PostgreSQL`** (green).
   - Upload your `.pdf`, `.docx`, or `.txt` resume (stored in `./resumes/` on the OCI instance).
   - Edit your skills, experience (`max_required_years`), target roles, and locations, then save.
4. Click **Scan** — jobs are stored in Supabase, and any jobs older than 7 days are automatically deleted from the database on every scan.

*(Optional)* For HTTPS / domain hosting, put [deploy/nginx.conf](../deploy/nginx.conf) in front of `127.0.0.1:8765` with Certbot/Let's Encrypt (`proxy_buffering off` is already configured for live scan SSE).
