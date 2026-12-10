"""Interactive, validated CRUD interface. Run with: python -m backend.cli"""
from .config import Config
from .drivers import DeviceError
from .services import backup, crud, inventory

_MENU = (
    ("1", "CREATE  Create Loopback0 from inventory"),
    ("2", "CREATE  Create a static IPv4 route"),
    ("3", "READ    Show interface status"),
    ("4", "READ    Show routing table"),
    ("5", "READ    Back up running config (.txt)"),
    ("6", "UPDATE  Change interface description"),
    ("7", "UPDATE  Set interface admin state"),
    ("8", "DELETE  Remove a Loopback interface"),
    ("9", "DELETE  Remove a static IPv4 route"),
    ("10", "OSPF+   Advertise network in OSPF"),
    ("11", "OSPF    Show OSPF neighbors"),
    ("12", "OSPF    Show OSPF interfaces"),
    ("13", "OSPF    Set OSPF interface cost"),
    ("14", "OSPF    Toggle OSPF passive-interface"),
    ("15", "OSPF-   Remove network from OSPF"),
    ("16", "CREATE  Create a VLAN (switches)"),
    ("17", "READ    Show VLAN database (switches)"),
    ("18", "DELETE  Remove a VLAN (switches)"),
)
_EXPECTED_ERRORS = (backup.BackupError, crud.CrudError, inventory.InventoryError, DeviceError, OSError)


def _choose_devices():
    devices = inventory.devices()
    print("Devices: " + ", ".join(device["name"] for device in devices))
    selection = input("Target device(s), comma-separated names or 'all': ").strip()
    if selection.lower() == "all" or not selection:
        return devices
    names = list(dict.fromkeys(name.strip() for name in selection.split(",") if name.strip()))
    if not names:
        raise inventory.InventoryError("Enter at least one device name.")
    return inventory.pick(names)


def _ask_route():
    while True:
        try:
            destination = input("Destination network in CIDR form (for example 203.0.113.0/24): ")
            next_hop = input("Next-hop IPv4 address: ")
            return crud.normalize_route(destination, next_hop)
        except crud.CrudError as exc:
            print(f"Invalid route: {exc}")


def _ask_interface():
    return crud.normalize_interface(input("Interface name (use the full name shown by the read action): "))


def _ask_ospf_network():
    destination = input("Network in CIDR form (for example 10.0.12.0/30 or 1.1.1.1/32): ")
    area = input("OSPF area [0]: ").strip() or "0"
    pid = input("OSPF process ID [1]: ").strip() or "1"
    return crud.normalize_ospf_network(destination, area, pid)


def _ask_confirmation(action, devices):
    targets = ", ".join(device["name"] for device in devices)
    print(f"WARNING: {action} on {targets} will be saved to startup-config.")
    return input("Type DELETE to confirm: ").strip() == "DELETE"


def _run_for_devices(devices, operation):
    for device in devices:
        try:
            result = operation(device)
            print(f"[OK] {device['name']}: {result.get('message', 'completed')}")
            if result.get("output"):
                print(result["output"])
            if result.get("filename"):
                print(f"      Backup file: {result['filename']}")
        except _EXPECTED_ERRORS as exc:
            print(f"[FAILED] {device['name']}: {exc}")


def _dispatch(choice):
    if choice not in {item[0] for item in _MENU}:
        print("Choose one of the listed numbers.")
        return
    try:
        devices = _choose_devices()
        if choice == "1":
            _run_for_devices(devices, lambda device: crud.create_loopback(device))
        elif choice == "2":
            route = _ask_route()
            _run_for_devices(devices, lambda device: crud.create_static_route(device, route["cidr"], route["next_hop"]))
        elif choice == "3":
            _run_for_devices(devices, crud.read_interfaces)
        elif choice == "4":
            _run_for_devices(devices, crud.read_routes)
        elif choice == "5":
            _run_for_devices(devices, backup.backup_device)
        elif choice == "6":
            interface = _ask_interface()
            description = crud.normalize_description(input("New description: "))
            _run_for_devices(devices, lambda device: crud.update_interface_description(device, interface, description))
        elif choice == "7":
            interface = _ask_interface()
            state = input("Set administrative state to 'up' or 'down': ").strip().lower()
            if state not in ("up", "down"):
                raise crud.CrudError("Enter 'up' or 'down'.")
            _run_for_devices(devices, lambda device: crud.update_interface_state(device, interface, state == "up"))
        elif choice == "8":
            number = input("Loopback number to delete: ").strip()
            name = crud.normalize_loopback(number)
            if _ask_confirmation(f"delete {name}", devices):
                _run_for_devices(devices, lambda device: crud.delete_loopback(device, number))
            else:
                print("Delete cancelled.")
        elif choice == "9":
            route = _ask_route()
            if _ask_confirmation(f"delete route {route['cidr']} via {route['next_hop']}", devices):
                _run_for_devices(
                    devices,
                    lambda device: crud.delete_static_route(device, route["cidr"], route["next_hop"]),
                )
            else:
                print("Delete cancelled.")
        elif choice == "10":
            net = _ask_ospf_network()
            _run_for_devices(
                devices,
                lambda device: crud.create_ospf_network(device, net["cidr"], net["area"], net["pid"]),
            )
        elif choice == "11":
            _run_for_devices(devices, crud.read_ospf_neighbors)
        elif choice == "12":
            _run_for_devices(devices, crud.read_ospf_interfaces)
        elif choice == "13":
            interface = _ask_interface()
            cost = crud.normalize_ospf_cost(input("OSPF interface cost (1-65535): "))
            _run_for_devices(devices, lambda device: crud.update_ospf_cost(device, interface, cost))
        elif choice == "14":
            interface = _ask_interface()
            mode = input("Set OSPF interface mode to 'passive' or 'active': ").strip().lower()
            if mode not in ("passive", "active"):
                raise crud.CrudError("Enter 'passive' or 'active'.")
            pid = crud.normalize_ospf_pid(input("OSPF process ID [1]: ").strip() or "1")
            _run_for_devices(
                devices,
                lambda device: crud.update_ospf_passive(device, interface, mode == "passive", pid),
            )
        elif choice == "15":
            net = _ask_ospf_network()
            if _ask_confirmation(f"remove OSPF network {net['cidr']} area {net['area']}", devices):
                _run_for_devices(
                    devices,
                    lambda device: crud.delete_ospf_network(device, net["cidr"], net["area"], net["pid"]),
                )
            else:
                print("Delete cancelled.")
        elif choice == "16":
            vlan_id = crud.normalize_vlan_id(input("VLAN ID (2-4094): "))
            vlan_name = crud.normalize_vlan_name(input("VLAN name (optional): "))
            _run_for_devices(devices, lambda device: crud.create_vlan(device, vlan_id, vlan_name))
        elif choice == "17":
            _run_for_devices(devices, crud.read_vlans)
        elif choice == "18":
            vlan_id = crud.normalize_vlan_id(input("VLAN ID to delete (2-4094): "))
            if _ask_confirmation(f"delete VLAN {vlan_id}", devices):
                _run_for_devices(devices, lambda device: crud.delete_vlan(device, vlan_id))
            else:
                print("Delete cancelled.")
    except _EXPECTED_ERRORS as exc:
        print(f"Action not run: {exc}")


def main():
    mode = Config.MODE.upper()
    print(f"NetPilot CRUD CLI - {mode} mode")
    print("Only fixed operations are available; every write is saved and read back for verification.")
    try:
        while True:
            print("\nCRUD menu")
            for key, label in _MENU:
                print(f" {key}. {label}")
            print(" 0. Exit")
            choice = input("Choose an action: ").strip()
            if choice == "0":
                print("Goodbye.")
                return
            _dispatch(choice)
    except (EOFError, KeyboardInterrupt):
        print("\nGoodbye.")


if __name__ == "__main__":
    main()
