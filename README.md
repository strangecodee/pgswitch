# pgSwitch - PostgreSQL HA Manager

pgSwitch is a lightweight PostgreSQL High Availability Manager designed to monitor and manage PostgreSQL streaming replication clusters. It provides real-time monitoring of primary and standby nodes, replication status, and lag detection.

## Features

- **Real-time Monitoring**: Continuously monitors PostgreSQL service status, replication health, and replication lag
- **Visual Cluster Topology**: Displays cluster topology with color-coded indicators for streaming status
- **Alert System**: Provides visual and audio alerts when PostgreSQL service goes down or replication is lost
- **Simple Interface**: Clean, easy-to-understand console interface
- **Log Management**: Automatic log rotation for monitoring history

## Architecture

pgSwitch operates as a monitoring tool for PostgreSQL replication clusters with two nodes:
- Primary node: Serves read-write traffic
- Standby node: Maintains synchronized replica of primary data

## Prerequisites

- Linux-based system
- PostgreSQL installed and configured with streaming replication
- `systemctl` for service status checks
- `paplay` or system bell for audio alerts (optional)

## Installation

1. Clone or download the pgSwitch repository
2. Run the setup script:

```bash
./scripts/setup.sh
```

This will:
- Copy pgSwitch to `/opt/pgswitch`
- Create a symlink at `/usr/local/bin/pgswitch`
- Install log rotation configuration

## Configuration

Edit the configuration file at `config/pgswitch.conf`:

```bash
LOCAL_NODE=192.168.56.10  # IP address of the current node
PEER_NODE=192.168.56.11   # IP address of the peer node
PG_VERSION=16             # PostgreSQL version
REPL_USER=replicator      # Replication user
REPL_PASS=root            # Replication password
```

## Usage

### Running the Monitor

1. Make sure PostgreSQL is installed and running on both nodes
2. Configure PostgreSQL streaming replication between the nodes
3. Update the configuration file `config/pgswitch.conf` with your node IPs and credentials
4. Run the monitoring interface:

```bash
pgswitch watch
```

### Initial Setup Process

When you first run `pgswitch watch`, the following will occur:

1. The system will prompt you for your local and peer node IP addresses
   - Press Enter to accept defaults from the config file
   - Or enter new IP addresses if needed

2. The monitor will connect to both PostgreSQL instances and begin tracking:
   - Service status (active/inactive)
   - Node roles (PRIMARY/SECONDARY)
   - Replication status (streaming/down)
   - Replication lag in seconds

3. The dashboard will refresh every 2 seconds showing real-time status

### Dashboard Interpretation

The live dashboard displays:
- **Cluster Topology**: Visual representation of primary and standby nodes
  - Green circle (🟢): Streaming replication is healthy
  - Red circle (🔴): Replication is down or unhealthy
- **Role**: Current role of the monitored node (PRIMARY/SECONDARY)
- **Service**: PostgreSQL service status (active/inactive)
- **Replication**: WAL receiver status on the standby node
- **Lag**: Time difference in seconds between latest transaction and replayed transaction

### Stopping the Monitor

To exit the monitoring interface, press `Ctrl+C` in the terminal.

## Dashboard Elements

- **Cluster Topology**: Shows primary and standby nodes with connection status
  - Green circle (🟢): Streaming replication active
  - Red circle (🔴): Replication down
- **Role**: Current role of the node (PRIMARY/SECONDARY)
- **Service**: PostgreSQL service status (active/inactive)
- **Replication**: WAL receiver status
- **Lag**: Time difference between latest transaction and replayed transaction

## Alerts

pgSwitch provides alerts when:
- PostgreSQL service goes down
- Replication is lost on secondary node

Alerts include:
- Visual flashing warning
- Audio notification
- Log entries

## Log Management

Logs are stored in `logs/pgswitch.log` and managed by logrotate with:
- Daily rotation
- 14-day retention
- Maximum size of 10MB per file
- Compression of rotated logs

## Security Considerations

- Ensure the configuration file has appropriate permissions to protect credentials
- Review the replication user permissions in PostgreSQL
- Monitor access to the pgSwitch installation directory

## Troubleshooting

- Check `logs/pgswitch.log` for detailed execution logs
- Verify PostgreSQL connectivity between nodes
- Confirm replication user has necessary permissions
- Ensure firewall allows connections between configured nodes

## License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.
