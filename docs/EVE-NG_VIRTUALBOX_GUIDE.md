# Building the demo lab: EVE-NG on VirtualBox

This guide builds the 4-device lab NetPilot uses in **live mode**. You can skip it and use **simulation mode**
(the default) until the lab is ready.

```
                 Management network 192.168.56.0/24  (VirtualBox host-only, EVE "Cloud0")
   Your PC .1 ─────────┬───────────┬───────────┬───────────┐
                     R1 .11      R2 .12      R3 .13      SW1 .14      (all on Gi0/0)

   R1 Gi0/1 ── R2 Gi0/1   10.0.12.0/30        R1 Gi0/3 ── SW1 Gi0/1   10.0.14.0/30
   R1 Gi0/2 ── R3 Gi0/1   10.0.13.0/30
   R2 Gi0/2 ── R3 Gi0/2   10.0.23.0/30        OSPF area 0 on the 10.0.x.x links
```

## 0. What you need
* A PC with **16 GB RAM** (recommended), a CPU with virtualization support (Intel VT-x / AMD-V) enabled in the BIOS, and about 40 GB free disk.
* **VirtualBox 7.x** (<https://www.virtualbox.org>).
* The **EVE-NG Community OVA** (<https://www.eve-ng.net/index.php/download/>).
* **Cisco IOSv** and **IOSvL2** qcow2 images. EVE-NG does not include them. Get them through a licence you hold
  (for example Cisco CML / VIRL). NetPilot does not supply or link to images.

## 1. Fix the Windows virtualization conflict first
EVE runs QEMU inside the VirtualBox VM, which needs *nested* virtualization. On Windows, Hyper-V, WSL2, "Virtual Machine Platform"
and "Windows Hypervisor Platform" make VirtualBox use Hyper-V instead, and nested VT-x is then usually unavailable. Symptoms: IOSv nodes
never start or run extremely slowly. If you hit this, turn them off (Windows features), run in an **administrator** prompt
`bcdedit /set hypervisorlaunchtype off`, and reboot. Undo with `bcdedit /set hypervisorlaunchtype auto`.
(This also disables WSL2/Docker Desktop until you undo it.)

## 2. Import EVE-NG
1. VirtualBox: **File, Import Appliance**, choose the EVE-NG `.ova`, import.
2. Open the VM's **Settings**:
   * **System, Processor**: 4 CPUs, tick **Enable Nested VT-x/AMD-V**. (If the box is greyed out, see step 1 or run
     `VBoxManage modifyvm "EVE-NG" --nested-hw-virt on` while the VM is powered off.)
   * **System, Motherboard**: at least **8192 MB** RAM (6144 MB is the minimum for this lab).
   * **Network, Adapter 1**: *Attached to* **Host-only Adapter**, *Promiscuous Mode* **Allow All**.
   * **Network, Adapter 2 (optional)**: **NAT**, only if EVE-NG needs internet access.
3. Check the host-only network: VirtualBox **Tools, Network** (older versions: *File, Host Network Manager*). The adapter should be
   `192.168.56.1/24`. Note the **DHCP range** (default `192.168.56.101-254`). The lab uses `.11-.14`, outside that range.

Equivalent commands (VM powered off; adjust names):
```
VBoxManage modifyvm "EVE-NG" --nested-hw-virt on --cpus 4 --memory 8192
VBoxManage modifyvm "EVE-NG" --nic1 hostonly --hostonlyadapter1 "VirtualBox Host-Only Ethernet Adapter" --nicpromisc1 allow-all
```

## 3. First boot of EVE-NG
1. Start the VM. Log in on its console as `root` with password `eve`, then follow the setup wizard
   (new root password, hostname, DNS domain, **IP via DHCP**, NTP, no proxy). It reboots.
2. The console login screen shows the VM's IP address (for example `192.168.56.101`). From your PC open `http://<that address>`
   and log in with `admin` / `eve`. **Change both default passwords.**

## 4. Upload the Cisco images
From your PC (WinSCP, or `scp`), copy each image to the EVE-NG VM as the folder name and file name EVE expects:

| Device | Folder on EVE-NG | File name |
| --- | --- | --- |
| IOSv router | `/opt/unetlab/addons/qemu/vios-adventerprisek9-m-15.9.3M6/` | `virtioa.qcow2` |
| IOSvL2 switch | `/opt/unetlab/addons/qemu/viosl2-adventerprisek9-m-15.2.7.4.0.1/` | `virtioa.qcow2` |

The folder must start with `vios-` or `viosl2-`; the rest can match your image version. Then, on the EVE-NG console or over SSH:
```
/opt/unetlab/wrappers/unl_wrapper -a fixpermissions
```

## 5. Build the lab in the EVE-NG web page
1. **Add new lab** (name it for example `NetPilot`).
2. Add nodes: three **Cisco vIOS Router** (name them `R1`, `R2`, `R3`) and one **Cisco vIOS L2 Switch** (`SW1`). Give each node 512 MB RAM
   (768 MB for the switch) if it asks. Leave the default NIC count.
3. Add an object: **Network, type `Management(Cloud0)`**. This is the bridge to VirtualBox's host-only network.
4. Draw the links (IOSv's first interface is `Gi0/0`):
   * `Gi0/0` of **every** node to the **Management(Cloud0)** object
   * R1 `Gi0/1` to R2 `Gi0/1`; R1 `Gi0/2` to R3 `Gi0/1`; R2 `Gi0/2` to R3 `Gi0/2`; R1 `Gi0/3` to SW1 `Gi0/1`
5. **Start all nodes** and wait 2 to 4 minutes for them to boot.

## 6. Give each node its starting configuration
Open each node's console (right-click, **Open console**) and paste the matching file from `lab/configs/`
(`R1.txt`, `R2.txt`, `R3.txt`, `SW1.txt`). Before pasting, replace `CHANGE_ME_PASSWORD` and
`CHANGE_ME_ENABLE_SECRET` with strong secrets of your own; use the same local-user password on all four nodes. Put that
local-user password in `.env`; configure
`NETPILOT_LAB_SECRET` there only if Netmiko needs to enter enable mode. Do not share the completed config files.
RSA key generation takes up to a minute on IOSv.

The starter configs are hardened: SSHv2 and SSH-only VTY access, HTTP disabled, password encryption, a login banner,
NTP, and local logging. The compliance audit should pass these seven policies. To demonstrate detection and repair,
use the explicit **Drift** action in simulation or a trusted lab; it deliberately introduces unsafe settings.

The OSPF sections also advertise each inventory loopback address. The Reachability tab uses those addresses after the
`Loopback0` bulk template creates the interfaces. If you already pasted an older config, add `network <loopback-ip> 0.0.0.0 area 0`
under `router ospf 1` on each device.

## 7. Check your PC can reach the devices
From PowerShell on your PC:
```
ping 192.168.56.11
ssh netadmin@192.168.56.11
```
Both must work before NetPilot live mode can. If `ssh` complains about key exchange or host key algorithms (old IOS offering only old
algorithms), try a newer IOSv image first. NetPilot uses Netmiko/paramiko, which accept more than a stock Windows `ssh` does.

| Problem | Likely cause |
| --- | --- |
| Ping fails | Adapter 1 is not host-only, promiscuous mode is not *Allow All*, node not connected to `Management(Cloud0)`, or the node is still booting |
| Ping works, SSH refused | RSA keys not generated, or `transport input` / `login local` lines missing |
| Nodes will not start | Nested virtualization is off (see step 1), or not enough RAM |
| Duplicate address | Another host in the host-only network uses `.11-.14` |

## 8. Switch NetPilot to live mode
1. In `.env` set `NETPILOT_MODE=live`, `NETPILOT_LAB_USERNAME=netadmin` and `NETPILOT_LAB_PASSWORD=<your password>`.
2. If your addresses differ, edit `data/inventory.json`.
3. Restart NetPilot and open the page. The badge in the top bar must say **LIVE LAB**. Keep the page open; NetPilot checks SSH
   availability every 10 seconds and automatically discovers when all inventory devices respond. Topology refreshes every 30 seconds.
