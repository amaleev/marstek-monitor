# Marstek Monitor

An unofficial, self-hosted dashboard for Marstek batteries. It collects telemetry on your local network, keeps history in SQLite, and shows live power, charge, temperature, diagnostic readings, and discharge reports in a browser.

- Browse historical charts and export raw samples to CSV.
- Save discharge tests with measured or estimated AC energy and data coverage.
- Compare battery runtime with planned outage windows and browse daily schedules for your group.
- Use the responsive dashboard in any of 22 interface languages. Choose a language from the sign-in screen, account page, or dashboard footer. You can also follow the browser’s language.
- Protect access with a local administrator account and optional two-factor authentication (TOTP).

[Browse the desktop and mobile screenshot gallery](docs/screenshots.md)

<a href="docs/screenshots/desktop/overview.webp"><img src="docs/screenshots/desktop/overview.webp" width="400" alt="Desktop overview with battery status and the outage forecast"></a>
<a href="docs/screenshots/mobile/overview.webp"><img src="docs/screenshots/mobile/overview.webp" width="160" alt="Mobile overview with battery status and the outage forecast"></a>

## Quick start

Install Docker with the Compose plugin on a host that can reach the battery. Get the Compose configuration for `v0.13.2` and set the image in `.env`. To try the outage forecast shown above, [build the current source checkout](#optional-build-from-source).

```sh
git clone --branch v0.13.2 --depth 1 https://github.com/amaleev/marstek-monitor.git
cd marstek-monitor
cp .env.example .env
printf '\nMARSTEK_IMAGE=ghcr.io/amaleev/marstek-monitor:v0.13.2\n' >> .env
```

If you already have a checkout, add or update `MARSTEK_IMAGE` in its `.env` file and keep your existing settings. Pull the image and start the monitor.

```sh
docker compose pull monitor
docker compose up -d --no-build
docker compose exec -T monitor python auth.py setup-key
```

Open the dashboard and enter the setup key. Create the administrator account, then enter the battery’s IPv4 address and port. The wizard can check the connection or let you configure it later. [Open the local dashboard](http://127.0.0.1:8080)

| Connection | Default port | Configuration |
| --- | --- | --- |
| Local API over UDP | `30000/udp` | Enable Local API in the Marstek mobile app. Use the port configured on the device. |
| Modbus TCP | `502/tcp` | Set `MARSTEK_PROTOCOL=modbus`. The register map targets Venus E 3.0 with unit ID `1`. |

Available methods, registers, and controls depend on the battery model and firmware. Keep the default polling interval initially and check connection stability before reducing it. [Marstek Device Local API](https://static-eu.marstekcloud.com/ems/resource/agreement/MarstekDeviceOpenApi.pdf) · [Community Venus E 3.0 register map](https://github.com/sphings79/marstek-modbus-suite/blob/main/custom_components/marstek_modbus/registers/e_v3.yaml)

### Optional build from source

In the checkout you want to build, set `MARSTEK_IMAGE=marstek-monitor:local` in `.env`. If you need an `.env` file, copy `.env.example` first. Run the following commands, then follow the dashboard setup above.

```sh
docker compose up -d --build
docker compose exec -T monitor python auth.py setup-key
```

### Optional environment settings

Edit `.env` to change startup defaults. If you do not have one yet, copy `.env.example` to `.env` first. Shell environment variables take precedence over `.env`. This Modbus example uses a documentation-only address. Replace it with your battery’s address.

```dotenv
MARSTEK_PROTOCOL=modbus
MARSTEK_HOST=192.0.2.10
MARSTEK_PORT=502
MARSTEK_POLL_INTERVAL=300
```

Apply environment changes with `docker compose up -d --no-build`. You can change the polling interval in the dashboard. The saved setting takes precedence over `MARSTEK_POLL_INTERVAL`.

## Access and controls

The included Compose file publishes the dashboard on the Docker host’s loopback interface. For remote access, use a private VPN and an HTTPS reverse proxy. Set `MARSTEK_SECURE_COOKIE=1` when the browser connects over HTTPS. Keep the battery’s API ports within your private network.

Enable TOTP in **Account** and save the one-time recovery codes. To recover access from the Docker host, run `docker compose exec monitor python auth.py reset-password`. It prompts for a replacement password, resets TOTP enrollment, and revokes existing login sessions.

In **Account → Account sign-in**, choose a session duration from 12 hours to 90 days or select **Until I sign out**. Saving applies to the current browser and future sign-ins. The server keeps a session without a deadline until it is revoked and renews its browser cookie when you open the monitor or account page. Clearing cookies can require a new sign-in.

Monitoring is read-only by default. To enable supported Modbus writes, configure a separate `MARSTEK_CONTROL_TOKEN` on the server and grant control access in the administrator’s browser. Granting access requires password confirmation and a one-time code if TOTP is enabled. Use the controls for a compatible station and confirm the effect on backup power before changing operational settings.

## History and backups

The named `telemetry` volume stores SQLite history, settings, and the local account. Use a separate Compose project and web port for each physical battery. Container replacement with the same project preserves the volume. `docker compose down -v` deletes it.

You can create a snapshot while the monitor is running.

```sh
(
  umask 077
  mkdir -p backups
  snapshot=$(mktemp backups/telemetry.XXXXXX) || exit 1
  trap 'rm -f -- "$snapshot"' EXIT
  docker compose exec -T monitor python database_backup.py backup > "$snapshot" &&
    mv "$snapshot" "$snapshot.sqlite3" && printf '%s\n' "$snapshot.sqlite3"
)
```

Keep database snapshots, environment files, setup keys, and credentials in private storage. A snapshot contains telemetry and account data.

To restore a snapshot, back up the current database first. Set `snapshot` to the backup file you want to restore. The restore command replaces the database and revokes active sessions.

```sh
snapshot=backups/telemetry.example.sqlite3
if [ -s "$snapshot" ]; then
  docker compose stop monitor &&
    docker compose run --rm --no-deps -T monitor python database_backup.py restore < "$snapshot" &&
    docker compose up -d --no-build
fi
```

### Reading discharge reports

The report uses reliable energy counters where available and otherwise estimates energy from sampled power. Review the coverage and source shown in the report. For a capacity comparison, use the same charge range, load, and temperature for the reference and the test. The resulting usable AC energy depends on the discharge cutoff and inverter losses.

### Estimating battery runtime during an outage

Open **Parameters → Outage schedule**. Enter a start and end time in your local time zone, or choose **Automatic (Ukraine)** and select your region and group. Automatic schedules are available for Kyiv, Kyiv region, Dnipropetrovsk (DTEK and CEK), Odesa region, and Lviv region. They require internet access from the Monitor server. You can enter a window manually for any location.

The battery card in **Overview** shows the next or current outage window. During an outage, **Battery time to reserve** estimates how long the battery can run at the current load. **Until scheduled end** shows how much time remains in the operator's window. The verdict estimates the charge left at the end or how much time is missing if the battery reaches its reserve earlier.

Expand **Daily schedule** to see the selected group's published windows for today and tomorrow in Kyiv time. The same list is available in **Parameters**. [See the forecast, schedule, and settings on desktop and mobile](docs/screenshots.md#monitoring).

Enter the expected discharge power in watts to get an estimate before an outage. If charging is already underway, the estimate assumes the current rate continues up to the configured target. During a scheduled window, the monitor can average recent battery discharge while the battery supplies the backup load, using measured power or an estimate from the station's power flows. When the operator has yet to publish an end time, the card shows battery runtime if it has usable load data. The verdict appears once an end time is available.

## Checks

```sh
docker compose config --quiet
python3 -m unittest discover -v
docker compose ps
curl -sS http://127.0.0.1:8080/api/ready
```

`/api/health` checks whether the web server responds. `/api/ready` reports telemetry readiness and can show `setup_required` before the first setup finishes. The dashboard, readings, and history require sign-in.

## References

The Local API integration uses the published Marstek protocol. The Modbus integration references the Venus E 3.0 register definitions from the Marstek Modbus Suite project. [Marstek Device Local API](https://static-eu.marstekcloud.com/ems/resource/agreement/MarstekDeviceOpenApi.pdf) · [Marstek Modbus Suite](https://github.com/sphings79/marstek-modbus-suite)

## License

Marstek Monitor is released under the [MIT License](LICENSE). See [Third-party notices](THIRD_PARTY_NOTICES.md) for upstream attribution.
