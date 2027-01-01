# Rocky Linux 9 / Ubuntu 26.04 UTM provisioning

`create-linux-utm` combines the existing Rocky Linux 9 and Ubuntu 26.04 UTM workflows. The OS-specific playbooks remain in their original directories and are not changed by this unified playbook.

Each inventory host selects its operating system and UTM template with `utm_os` and `utm_template_name`. See [`inventory_linux_utm.example.yml`](../inventory/inventory_linux_utm.example.yml) for a mixed-OS inventory example. Copy it to a private inventory file and adjust names and addresses; private inventories are ignored by Git.

Supported `utm_os` values:

- `rocky9`: provisions through root, then configures the shared `ansible-user` account with passwordless sudo; configures static IPv4 with NetworkManager while retaining IPv6 SLAAC.
- `ubuntu26`: provisions through the template's `toshiyuki` account, then configures the same `ansible-user` account and public key; configures static IPv4 with Netplan while retaining IPv6 SLAAC.

Both guest OSes use the public key matching the existing `~/.ssh/id_ed25519` provisioning key. Set `ansible_user: ansible-user` and `ansible_ssh_private_key_file: ~/.ssh/id_ed25519` in the inventory for subsequent Ansible commands.
The existing-guest configuration path also adds this account using its current OS-specific SSH account as a one-time bootstrap.

The guest interface layout and UTM host-side bridge interfaces are defined once in [`inventory/group_vars/all.yml`](../inventory/group_vars/all.yml): management uses host `vlan2` and guest `enp0s1`; LAB and DMZ use host `vlan0`/`vlan1` and the guest's first/second additional NIC. The KVM wrapper copies the same inventory group variables to its remote execution host.

Per-VM IP addresses and guest settings stay in the selected inventory. `utm_global_ipv6_prefix`, `utm_ipv4_prefix_length`, `utm_ipv4_gateway`, and `utm_ipv4_dns_servers` may be inherited from the inventory's `all.vars` or host groups. `utm_network_connection` remains accepted as a legacy alias for the management guest interface; new inventories should omit it and use the shared topology mapping. `utm_provision` may be set per host or inherited from a group and must be `clone` or `existing`. Existing guests additionally require `utm_ssh_alias`.

Clone provisioning initially connects over an RA-assigned IPv6 address matching `utm_global_ipv6_prefix`; the Mac management interface must also have IPv6 enabled. On VLAN20, the inventory prefix is `fd12:3456:789a:20:`. The configured static IPv4 address is applied after that initial SSH connection.

By default, before a clone is started, its UTM `config.plist` and UTM's in-memory configuration are updated using the host-interface mapping in the shared topology. A LAB address adds a guest interface on `vlan0`; a DMZ address adds one on `vlan1`. DMZ-only guests therefore use their first additional NIC, without a dummy LAB interface. Guests with both addresses use their first additional NIC for LAB and their second for DMZ. Running VMs are not modified; if their bridge configuration needs changes, the playbook reports an error instead. The opt-in Host Only workflow below uses explicit NIC roles instead.

After the management interface is configured, provisioning also configures each optional LAB/DMZ address on its corresponding guest interface. Rocky guests use NetworkManager profiles; Ubuntu guests use Netplan. Both networks may be configured on one guest. Existing UTM guests must already have the corresponding bridged interfaces. The LAB/DMZ interfaces do not install default routes; the management interface retains `utm_ipv4_gateway`, which must be `192.168.20.1` for hosts using either network.

Run commands from the repository root and always select exactly one inventory with `-i`:

```sh
# Create/configure cloned VMs and update /etc/hosts
PATH="/opt/homebrew/bin:$PATH" ansible-playbook \
  -i inventory/inventory_linux_utm.yml \
  --ask-become-pass \
  create-linux-utm/create-linux-utm.yml

# Create/configure VMs without changing /etc/hosts
PATH="/opt/homebrew/bin:$PATH" ansible-playbook \
  -i inventory/inventory_linux_utm.yml \
  --ask-become-pass \
  create-linux-utm/create-linux-utm.yml \
  --skip-tags hosts_file

# Update only the selected inventory's /etc/hosts entries
PATH="/opt/homebrew/bin:$PATH" ansible-playbook \
  -i inventory/inventory_linux_utm.yml \
  --ask-become-pass \
  create-linux-utm/create-linux-utm.yml \
  --tags hosts_file

# Delete the selected inventory VMs (requires typing DELETE)
PATH="/opt/homebrew/bin:$PATH" ansible-playbook \
  -i inventory/inventory_linux_utm.yml \
  --ask-become-pass \
  create-linux-utm/create-linux-utm.yml \
  --tags delete \
  --skip-tags remove_hosts_file
```

Before cloning, each selected template must already exist in UTM and be stopped. The playbook does not start or modify templates. Templates must be prepared for their corresponding OS as described in the Rocky Linux and Ubuntu playbook READMEs. For Ubuntu templates, the `toshiyuki` account must have passwordless sudo, SSH key authentication, QEMU Guest Agent, and the Netplan DHCPv4/SLAAC baseline configured. For Rocky templates, root SSH and QEMU Guest Agent must be available.

Deletion protects every `utm_template_name` specified by the inventory. The `remove_hosts_file` tag controls only removal of `/etc/hosts` entries and is independent of the VM deletion confirmation.

For non-interactive deletion, explicitly confirm with `-e utm_delete_confirmation_input=DELETE`; otherwise the playbook prompts for `DELETE`.

During creation, UTM clones are provisioned concurrently, each as an independent inventory host. Ansible's `forks` setting limits the number running at once; use `-f` to override it for a run (for example, `-f 8`). Each guest uses a separate SSH known-hosts file during provisioning to avoid concurrent writes to the shared file.

A guest is skipped with a warning if its UTM VM name differs from its inventory hostname, or if its current guest hostname is neither the inventory hostname nor a clean template default. Other UTM guests continue provisioning. A guest that fails another provisioning task is also reported as skipped, and is excluded from the hosts-file update. Opted-in Host Only provisioning additionally reports a failure rather than hiding it as a skip.

## Host Only policy integration

Host Only integration is opt-in per clone. With the option absent or `false`,
the existing Bridged workflow is unchanged. For an opted-in host, set the
ordered NIC roles in its private inventory, for example:

```yaml
utm_host_only_registration_enabled: true
utm_host_only_nic_roles:
  - host_only_uuid: "12345678-1234-1234-1234-123456789ABC"
  - bridge: "example0"
```

Replace the example UUID and interface with the intended values. The role order
is management, then LAB and DMZ when those addresses are configured; exactly
one role is required for each guest NIC. At least one role must be Host Only.
The inventory's normal guest network settings must be appropriate for those
roles. Existing, non-clone guests cannot use this option.

The root-side transaction holds the Bridge Manager's apply lock and refuses to
proceed if automatic Apply authorization exists, the Executor is not READY, or
a transaction Guard exists. It does not change authorization. The deployed
Collector must scan UTM's Documents directory, its loaded job must match its
LaunchAgent, and its complete fresh inventory must match the Policy before
cloning. The Collector user runs UTM operations; Policy and ownership records
are managed as root. The playbook cannot configure Collector roots.

The stopped template is exported to private staging, given a new VM UUID and
NIC identities, and imported through UTM. Its ownership is recorded before
import. After UTM saves its cached configuration, NIC identity is checked,
fresh Collector output is compared, and only the owned MACs are added to the
Policy before startup. The saved and cached identity checks do not prove the
network actually used after startup; runtime Host Only connectivity has not been
verified. Interrupted transactions retain their ownership record for retry.

Keep the option and roles in the inventory when deleting the VM. Deletion uses
the recorded ownership, retains template protection and explicit confirmation,
and removes only the owned identities after Collector confirms disappearance.
It refuses to remove the last MAC required by a configured network. Legacy
create, existing-guest configuration, and delete paths reject a recorded VM by
name or UTM UUID, including a renamed VM. These checks and each legacy UTM
mutation hold the manager lock when the manager is installed. Because the
journal is root-only, legacy operations now also require become privileges;
UTM commands themselves still run as the invoking user.

Every imported NIC receives a new MAC. The worker checks the template NICs,
all registered UTM cached and saved NICs, and other NICs of the clone before
import, and checks again before Policy reconciliation. It refuses to proceed
if a registered VM's saved configuration cannot be verified. External UTM
operations that do not use this playbook do not take its lock and must not run
concurrently.

### Interrupted transactions

The following isolated tests exercise the recovery boundaries without changing
UTM or the deployed Collector and Policy:

```sh
python3 -m unittest discover -s tests -p 'test_utm_host_only_transaction.py'
```

They interrupt (1) after recording ownership but before import, (2) after
import but before recording NICs, (3) after updating Policy but before startup,
and (4) after deleting the VM but before updating Policy. In each case verify
the recorded UUID and expected VM state, that no unintended MAC was added or
removed, and that rerunning the same enabled inventory completes the operation.
The tests also verify that enabled auto-Apply authorization blocks create,
delete and Policy replacement.

For an actual interruption, first leave the VM, journal, staging and Policy
unchanged. Do not start the VM or switch to the legacy path. An authorized
administrator should privately record the journal's VM UUID, NIC pairs and
staging path, inspect the UTM VM and a fresh complete Collector inventory, and
compare them with Policy. Never publish those records. If auto-Apply
authorization exists, retry is refused; do not change authorization from the
playbook. Retry only after an administrator independently establishes an
approved manual-safe state, and only with the original enabled inventory.

If staging is missing before import, identity differs, the journal is corrupt,
an unexpected inventory difference exists, or the last required MAC would be
removed, automatic recovery may be impossible. Do not delete the journal,
modify the Policy, or adopt a same-named VM merely to make a retry pass. An
administrator must reconcile the exact VM UUID, saved NICs, staging backup,
fresh inventory and Policy under the manager lock, with authorization absent
and Executor READY and Guard absent. Restore the exact verified staged bundle
if available and retry.

If staging cannot be restored and the journal has no recorded NIC pairs, an
administrator may retire that one record only after privately backing it up
and, while holding the manager lock, rechecking all of the following: the
manual-safe state above; no UTM VM with either the recorded name or UUID;
the exact recorded staging bundle is absent; the fresh complete inventory
equals the unchanged Policy; and the reread journal still has no NIC pairs.
Use `JournalStore.remove(name, transaction)` with the active
`locked_manual_transaction` token, verify the record is gone and the Policy
is unchanged, then retry creation from the original enabled inventory.
If any condition is uncertain, or NIC pairs were recorded, preserve the
evidence and arrange a separately reviewed repair instead. Never clear a Guard
or disable/re-enable auto-Apply as part of recovery.
