# Demo script (about 10 minutes)

**Before you start:** run NetPilot, open `http://127.0.0.1:5000`, and check the top-bar badge (SIMULATION or LIVE LAB). In live mode,
make sure all four lab nodes are booted. Click **Reset simulation** (simulation mode) for a clean start. Discover once before
creating an outage so NetPilot has a baseline topology to compare.

## Safety story

| Step | Do | Say |
| --- | --- | --- |
| 1 Link failure | Open **Topology**. Click a node to view its ports, OSPF config, and running configuration in the Device Inspector. In simulation, use the link control to shut one interface. In live mode, open the R1 console and run `configure terminal`, `interface GigabitEthernet0/1`, `shutdown`. Run discovery again. | "The neighbor disappears from CDP, but NetPilot remembers the link and marks it down in red." |
| 2 Apply a change | Open **Operations → Create**, preview **Create Loopback0**, and apply it to all devices. | "One validated change is applied and read back on each device. The app keeps the previous setting for rollback." |
| 3 Prove health | Open **Reachability** and click **Check network health**. | "Every device pings the other loopbacks over the routed network, and we can see the OSPF neighbors as well." |
| 4 Roll back | In **Operations**, click **Rollback last template change** and confirm. Check the per-device result. | "The previous value is restored and checked again; failures remain visible rather than being hidden." |
| 5 Export | Click **Export report** and open or print the downloaded HTML file. | "The current device, link, health, compliance, and activity results are ready to share." |

Restore any live interface you shut from its console with `no shutdown`. The Reachability matrix pings inventory loopbacks when
configured (management IPs otherwise); it is a routing check, not an end-to-end application traffic test. Live device and EVE-NG
behavior have not been verified in this environment.

## GUI CRUD demonstration

Open **Operations**. Choose targets explicitly (or use the **All** / **Routers** / **Switches** presets); in live mode, use only the trusted lab. Demonstrate each category from the GUI using OSPF and basic IOS CLI actions:

1. **Create:** advertise a test OSPF network (for example `10.0.99.0/30`, area `0`), create Loopback0 from inventory data, or add a test static route (`203.0.113.0/24` via `192.0.2.1` in simulation).
2. **Read:** inspect OSPF neighbors (`show ip ospf neighbor`), OSPF interfaces (`show ip ospf interface brief`), interface status, and the routing table; save a `.txt` running-config backup.
3. **Update:** adjust OSPF interface cost (`ip ospf cost`) or `passive-interface`, change a non-management interface description, or set a non-management interface up/down.
4. **Delete:** remove the test OSPF network, static route, or Loopback0. Type `DELETE` for each persistent deletion. Fixed bulk templates are also integrated here: Loopback0 is under **Create**; NTP, banner, logging, and management-interface labels are under **Update**. Click **Preview IOS commands** before applying any operation; the rollback control appears with operation results after a bulk-template change.

The GUI shows per-device job results and auto-expands output for `read_*` operations. Every configuration write is saved
and checked with a read-back command. The GUI blocks shutting down an interface carrying the management IP. The same
operations (`1–9` basic CLI, `10–15` OSPF) are also available from `python -m backend.cli`.

## Existing guided walkthrough

| Step | Do | Say |
| --- | --- | --- |
| Intro | Show the Overview tab | "Four devices. A person would log in to each, one at a time. Python will log in to all of them together." |
| 1 Discover | Run step 1, then open **Topology** | "Nobody drew this. Each device reported its neighbours, and the map is built from that. If a cable moves, this changes." |
| 2 Audit | Run step 2, open **Compliance** | "The hardened starter baseline passes seven security rules on every device." |
| 3 Drift | Run step 3 | "The explicit demo action introduces Telnet, HTTP, SSHv1, and password-encryption violations." |
| 4 Detect | Run step 4 | "The next audit catches the simulated or lab drift and the score drops." |
| 5 Fix | Run step 5 | "One click: fix every failing rule everywhere, save, and check again. Compliance goes back to 100%." |
| 6 Bulk | Run step 6 and point at the race bars | "One template, but each device gets its own loopback address from the inventory. Compare the manual estimate with the measured automated time. And every device was read back to prove the change is there." |
| 7 Backup | Run step 7 | "A dated copy of every configuration." |
| 8 Diff | Run step 8 | "A change was pushed to everyone, and the diff shows exactly which line changed. That is your audit trail and rollback source." |

**Optional extras**
* **Outage:** on Overview click *Simulate outage* on R3 (simulation mode) or shut a node in EVE-NG (live mode), then run a bulk change.
  The other devices still succeed and R3 reports a clear error. "Automation must handle failure, not just success."
* **Custom change:** in **Operations**, select a template, preview the commands first, then apply them to a subset of devices.
* **Restore a backup:** in **Backups**, select the device and saved snapshot, type `RESTORE`, and run the restore. LinkWatch saves the current config as a new backup before applying supported changes; it blocks management-interface changes and unsupported IOS differences.

**Questions you may get**
* *Is it safe?* Fixed command templates, validated inputs, preview before apply, and every change is read back from the device.
* *What about a thousand devices?* Same code; raise `MAX_WORKERS` and use a real inventory source (see DOCUMENTATION, "Extending").
* *The manual time looks invented.* It is an assumption you can change (`MANUAL_MINUTES_PER_DEVICE`); the automated times are measured.
