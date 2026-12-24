# UFS test suite

pytest tests for `scx_weightedcg`: load, unload and restart under load, a stress-ng mix, the loader's options and lifecycle, regressions of fixed bugs (cgroup churn, time-sensitive saturation beyond the kernel's 30 s watchdog and the starvation guard, the loader's statistics under time-sensitive saturation, mixed CPU masks in one time-sensitive cgroup), and unit tests of the harness itself.

## Running

```bash
make test-offline                 # the harness's own unit tests: no root, no sched_ext
make test                         # quick tests on this machine (sched_ext kernel, scheduler not running)
make test MARK="quick or long"    # also the long tests
make vm-test                      # quick tests in a virtme-ng VM
```

To run pytest directly (as root): `sudo -E python3 -m pytest -m quick -v`.

`tests/vm/run.sh` runs the suite in a virtme-ng VM with a sched_ext kernel. The guest shares the host's root filesystem; `tests/vm/guest.sh` builds the scheduler against the guest kernel and runs pytest there. Needs virtme-ng, `busybox-static`, QEMU and `/dev/kvm` (group `kvm`).

```bash
tests/vm/run.sh --kernel /boot/vmlinuz-... -- -m quick              # an installed kernel
tests/vm/run.sh --kit debian:7.3.4+deb13-amd64 -- -m quick          # a prebuilt one (tests/vm/kernel-kit.sh)
UFS_VERISTAT=1 tests/vm/run.sh ...                                  # also verifier statistics (veristat)
```

`kernel-kit.sh` fetches a distro kernel with sched_ext (`debian:RELEASE`, `mainline:VERSION`) and its matching headers.

## Results

Logs go to `results/tests/<timestamp>/<test>/` (`loader-N.log`, `kmsg-N.log`, `stress-ng-*.log`). Measurements are test properties; export them with `--junitxml=results.xml`.

## Configuration

| Variable | Default | |
|---|---|---|
| `UFS_REPO` | this repository | the repository whose loader is tested (a copy of it) |
| `UFS_ARTIFACTS` | `results/tests/<timestamp>` | |
| `BPFTOOL` | `bpftool` | |
| `UFS_TEST_VM` | detected | `1` for the looser timing limits of a VM ([ufs/limits.py](ufs/limits.py)) |
| `UFS_CHURN_N` | 300 | cgroups in the cgroup churn test |
| `UFS_SATURATION_S`, `UFS_GUARD_DUR_S` | 45, 120 | Time-sensitive saturation in the watchdog and starvation-guard tests |
| `UFS_LOAD_MAX_S` | 900 | the longest a workload process may run |
| `UFS_REQUIRE` | | `1`: a missing tool, bpftool or sched_ext fails a test instead of skipping it (the CI sets it) |
