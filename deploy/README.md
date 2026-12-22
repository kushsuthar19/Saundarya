# Saundarya watchdog

Restarts the app automatically when it stops answering.

Every minute it calls `http://127.0.0.1:8000/api/health`. That address
returns 200 when the app and the database answer, and 503 when the
database doesn't. After **3 failures in a row** (no answer within 10 s, or
any 5xx), it runs `systemctl restart saundarya`.

**Nothing here installs itself.** Install it on the server once, by hand,
after the new code (with the new `/api/health`) is deployed.

## Before installing, check two things

1. The app's port. Run `systemctl cat saundarya` and look at the
   `--port` in `ExecStart`. If it isn't 8000, change `HEALTH_URL` in
   `saundarya-watchdog.service`.
2. The unit name is `saundarya` (that's what `deploy.yml` restarts). If
   it's different, change `SERVICE`.

## Install (on the server, from the project folder)

```bash
sudo cp deploy/saundarya-watchdog.sh      /usr/local/bin/saundarya-watchdog.sh
sudo chmod 755                            /usr/local/bin/saundarya-watchdog.sh
sudo cp deploy/saundarya-watchdog.service /etc/systemd/system/
sudo cp deploy/saundarya-watchdog.timer   /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now saundarya-watchdog.timer
```

## Check it's working

```bash
systemctl list-timers saundarya-watchdog.timer     # next run time
journalctl -u saundarya-watchdog -n 20             # its messages
curl -i http://127.0.0.1:8000/api/health           # should be HTTP 200
```

When everything is healthy, it logs nothing. It only logs failures and
restarts.

## Turn it off / remove

```bash
sudo systemctl disable --now saundarya-watchdog.timer
sudo rm /etc/systemd/system/saundarya-watchdog.{service,timer} /usr/local/bin/saundarya-watchdog.sh
sudo systemctl daemon-reload
```
