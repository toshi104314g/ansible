# Rocky Linux 9 / Ubuntu 26.04 KVM provisioning

This playbook provisions Rocky Linux 9 and Ubuntu 26.04 guests on a Linux host using system libvirt/KVM. Run it on the Ubuntu KVM host itself; libvirt commands are executed locally through `qemu:///system`. It does not manage UTM.

Each host in the selected inventory must set:

- `kvm_os`: `rocky9` or `ubuntu26`
- `kvm_template_image`: a libvirt storage volume in the selected `kvm_storage_pool`
- `kvm_vm_name`: the libvirt domain name
- `ansible_host`: the guest's reserved static IPv4 address, except for DHCP-only guests using `kvm_temporary_management`
- `kvm_provision`: `clone` or `existing`

The host-side network topology is defined in [`inventory/group_vars/all.yml`](../inventory/group_vars/all.yml): management defaults to bridge `br20`, with LAB and DMZ on `br100` and `br200`. An inventory may override the management attachment with `kvm_network_name` (an active libvirt network) or `kvm_bridge_name` (an existing Linux bridge), but not both. `kvm_storage_pool`, `kvm_ipv4_prefix_length`, `kvm_ipv4_gateway`, and `kvm_ipv4_dns_servers` may be inherited from inventory groups or `all.vars`. The KVM remote wrapper stages the selected inventory's adjacent `group_vars` directory on the KVM host. Cloned guests of both OSes receive the shared `ansible-user` account with passwordless sudo and the public key matching the controller's existing `~/.ssh/id_ed25519`. They also allow root SSH using configured public keys; SSH password authentication remains disabled. Set `ansible_user: ansible-user` and `ansible_ssh_private_key_file` in the inventory for subsequent Ansible commands. An optional `kvm_additional_ssh_public_key_file` adds another public key to cloned guests and to existing guests' `authorized_keys`. Private keys are never copied into guests or committed. Root SSH configuration applies to new clones; existing guests are unchanged.
The existing-guest configuration path likewise creates and verifies `ansible-user` using the existing OS-specific SSH account as a bootstrap.

Optional per-host `lab_ipv4_address` and `dmz_ipv4_address` settings request the logical LAB and DMZ networks. Their bridge attachments come from the shared topology (`br100` and `br200` by default), rather than being repeated on each VM. Both addresses can be set to attach and configure both bridges. The playbook verifies that each requested bridge is active; it creates clone interfaces with `virt-install` and adds any missing interfaces to existing domains with live and persistent libvirt configuration. After configuring the management address, it assigns each optional `/24` address to the interface identified by its bridge MAC. Rocky guests use NetworkManager; Ubuntu guests use Netplan. LAB/DMZ interfaces do not add default routes, and their management gateway must remain `192.168.20.1`.

An additional private bridge can be selected per host with `private_ipv4_bridge_name`. Set `private_ipv4_address` for a static address; the guest receives that address on the private interface without a default route. Set `private_ipv4_dhcp: true` when that interface should use DHCP instead. In DHCP mode, `private_ipv4_address` may record the intended DHCP reservation address; it is not configured statically or required to be available during VM creation. DHCP server and relay configuration remain separate.

A DHCP-only Rocky guest without `ansible_host` can set `kvm_temporary_management: true`. The KVM host must have `iputils-arping` installed; a prerequisite check stops the run before cloning if it is missing. During provisioning, the playbook selects an address from `192.168.20.201-192.168.20.254`, excluding inventory addresses and `/etc/hosts` entries and probing each candidate with ARP on the temporary management bridge. It uses that address for cloud-init and SSH, configures the private interface for DHCP, then disables the management profile and detaches the management NIC. QEMU Guest Agent verifies the guest after detachment. The temporary address is never added to the controller's `/etc/hosts`. ARP cannot detect offline devices or DHCP reservations, so use a range excluded from the DHCP pool.

[`inventory_linux_kvm_br0.example.yml`](../inventory/inventory_linux_kvm_br0.example.yml) shows a mixed-OS inventory using addresses in `192.168.20.0/24`. It inherits the shared management bridge `br20`, so each VM interface connects directly to the host's existing Linux bridge—no intermediary libvirt network is created or required. The playbook verifies that the bridge exists and is up. Use addresses reserved for these VMs. Clone provisioning uses static IPv4 (`dhcp4: false`), enables DHCPv6 and IPv6 router advertisements (`dhcp6: true`, `accept-ra: true`), and configures Rocky guests to boot with SELinux disabled. Verification checks these settings and requires a dynamic global-scope IPv6 address, including a ULA; an IPv6 default route is not required. Ubuntu cloud images do not enable SELinux by default.

The controller requires `virsh`, `virt-install`, `qemu-img`, cloud-init-capable template images, the libvirt/KVM services, and permission to manage system libvirt and the selected storage pool. The templates should expose their primary virtio interface as `eth0` on Rocky Linux and `ens3` on Ubuntu so cloud-init can apply the IP configuration. The playbook creates and validates guest disks and domains, configures static IPv4 plus DHCPv6/router-advertisement IPv6 through cloud-init, installs `qemu-guest-agent`, `openssh-server`, and `bash-completion` through cloud-init's package manager, starts the guest agent through a virtio channel, waits for cloud-init and the guest agent to finish starting, and verifies SSH access, hostname, address, bash-completion, and Ubuntu NOPASSWD sudo. Package repositories must be reachable on first boot if the packages are not already present in the image. Templates and storage volumes are not modified.

Cloned guests are provisioned concurrently as independent inventory hosts. Ansible's `forks` setting limits the number running at once; use `-f` to override it for a run (for example, `-f 8`). Each guest uses its own SSH known-hosts file during provisioning to avoid concurrent writes to a shared file. A guest is skipped with a warning if its KVM domain name differs from its inventory hostname, its name collides with its template image, or any guest-specific provisioning or verification task fails. The current guest hostname is checked before additional guest configuration. Other clones continue, and skipped guests are excluded from the controller hosts-file update.

Before provisioning each clone, its IPv4 address is checked against the Ubuntu controller's `/etc/hosts`; an address already assigned to another hostname causes only that clone to be skipped. When run through the Mac wrapper, the Mac `/etc/hosts` is checked too.

## Prepare the KVM host

Install the KVM/libvirt tooling and enable system libvirt. Add the login user to the `libvirt` and `kvm` groups, then log out and back in so the new group memberships take effect. The account must be able to use `virsh -c qemu:///system` without sudo.

For inventories using `kvm_network_name`, prepare and activate that libvirt network before running the playbook. It must provide NAT/forwarding as needed. Keep static addresses outside the network's DHCP pool or reserve them for the corresponding guests. The sample uses a private NAT network with gateway `192.168.250.1`, static guests `.20` and `.21`, and a DHCP pool starting at `.100`:

```xml
<network>
  <name>ansible-kvm</name>
  <forward mode='nat'/>
  <bridge name='virbr-ansible' stp='on' delay='0'/>
  <ip address='192.168.250.1' netmask='255.255.255.0'>
    <dhcp>
      <range start='192.168.250.100' end='192.168.250.254'/>
    </dhcp>
  </ip>
</network>
```

Save the XML on the KVM host, then define, start, and enable the network:

```sh
virsh net-define ansible-kvm.xml
virsh net-start ansible-kvm
virsh net-autostart ansible-kvm
```

Place one cloud-init-capable qcow2 image for each OS in the selected libvirt storage pool. For example, download the official Ubuntu 26.04 cloud image to a temporary location, then import it into the `default` pool as `ubuntu-26.04-cloudimg-amd64.img`. Do not use an installed VM's active disk as a template. Rocky images should be compatible with cloud-init and support root SSH keys.

Ensure the KVM controller has `~/.ssh/id_ed25519` and its matching `~/.ssh/id_ed25519.pub`; cloud-init installs that public key into `ansible-user` on the guest. The playbook uses a separate `~/.ssh/known_hosts.ansible-kvm` file.

## Run

Run from the repository root on the KVM host, selecting exactly one inventory:

```sh
# Create/configure the mixed-OS example VMs and update the Ubuntu hosts file
ansible-playbook \
  -i inventory/inventory_linux_kvm.example.yml \
  create-linux-kvm/create-linux-kvm.yml

# Optional: create/configure guests without changing the Ubuntu hosts file
ansible-playbook \
  -i inventory/inventory_linux_kvm.example.yml \
  create-linux-kvm/create-linux-kvm.yml \
  --skip-tags hosts_file

# Update only /etc/hosts (requires sudo/become authentication)
ansible-playbook \
  -i inventory/inventory_linux_kvm.example.yml \
  create-linux-kvm/create-linux-kvm.yml \
  --tags hosts_file \
  -K

# Delete VMs selected by the inventory and remove their /etc/hosts entries
# (requires sudo and typing DELETE)
ansible-playbook \
  -i inventory/inventory_linux_kvm.example.yml \
  create-linux-kvm/create-linux-kvm.yml \
  --tags delete \
  -K
```

Deletion stops and undefines only domains listed in the selected inventory, removes their attached storage, and removes their entries from the Ubuntu KVM controller's `/etc/hosts`. It does not remove template image volumes or the libvirt network. Review the inventory carefully before confirming deletion. If the controller user has passwordless sudo, `-K` is not required.
