# MiMi CloudAndroid 0.1

An owner-only Hikka panel for a dedicated Android test instance. The module is an ADB controller, not an emulator installer. It never mounts a Docker socket, launches privileged containers, or publishes ADB.

## 1. Diagnose first

Load cloudandroid.py with .dlmod, then run .android in Saved Messages and select Diagnostics. The checks run inside the Hikka environment, not necessarily on the Docker host. Binder and KVM checks in Hikka cannot establish whether the host supports ReDroid.

## 2. Host prerequisites (manual, administrator only)

Use a dedicated trusted Linux host with Docker and kernel Binder support. See the official deployment guide: https://github.com/remote-android/redroid-doc/tree/master/deploy

Check on the host, not in the Hikka container:

```sh
uname -m
uname -r
grep -w binder /proc/filesystems || true
ls -ld /dev/binder* /dev/kvm 2>/dev/null || true
docker info
```

ReDroid uses Binder, not KVM. A missing Binder module may require the hosting provider to enable kernel support. Do not try to bypass provider restrictions. ReDroid requires a privileged container, which is not a security sandbox; run only trusted apps on a dedicated test host. Do not run this on a shared host with untrusted users.

After verifying kernel prerequisites and explicitly accepting the privileged-container risk, the host administrator can start one Android 14 instance:

```sh
docker volume create mimi-redroid-data
docker run -d --name mimi-redroid --privileged \
  -v mimi-redroid-data:/data \
  -p 127.0.0.1:15555:5555 \
  redroid/redroid:14.0.0-latest androidboot.redroid_gpu_mode=guest
docker logs --tail 100 mimi-redroid
```

Do not publish 5555/15555 publicly. For production pin a reviewed image digest; the example uses the official mutable Android 14 tag for initial testing. Existing containers can be started/stopped using docker start/stop mimi-redroid. Stop does not erase the named data volume.

## 3. Local ADB endpoint

If Hikka runs directly on that same host, install adb and the loopback endpoint already matches the module. If Hikka runs inside Docker, its localhost is separate. A host loopback port will NOT automatically be available there.

For an existing Hikka container named hikka, one option is a private Unix socket through its existing /data mount. Requires administrator access and socat on both sides, plus adb inside Hikka. On a Debian-derived Hikka image, install dependencies explicitly:

```sh
docker exec -u 0 hikka sh -c 'apt-get update && apt-get install -y --no-install-recommends adb socat'
```

Install socat on the host using the host's package manager. Verify the mount and UID before continuing:

```sh
docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}' hikka
docker exec hikka id
```

The following assumes a real shared /data mount and a non-root Hikka process. If the default exec UID differs from the actual Hikka process UID, use the actual process UID instead. Run as the host administrator; keep the relay foreground for the first test.

```sh
HIKKA_DATA="$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}' hikka)"
HIKKA_UID="$(docker exec hikka id -u)"
test -n "$HIKKA_DATA" && test "$HIKKA_UID" != 0 || exit 1
install -d -m 0700 -o "$HIKKA_UID" "$HIKKA_DATA/runtime/cloudandroid-access"
socat UNIX-LISTEN:"$HIKKA_DATA/runtime/cloudandroid-access/adb.sock",fork,mode=0600,user="$HIKKA_UID" TCP:127.0.0.1:15555
```

In another host terminal, after checking the socket exists and no unrelated service uses port 15555 inside Hikka:

```sh
docker exec -d hikka socat TCP-LISTEN:15555,bind=127.0.0.1,reuseaddr,fork UNIX-CONNECT:/data/runtime/cloudandroid-access/adb.sock
```

This relay is not an authentication protocol: access is limited by the private filesystem socket and local network namespaces. Do not share either namespace with untrusted processes. If the socket is stale after stopping the relay, verify no relay is running before removing that socket. No Docker socket is mounted into Hikka. If the provider forbids privileged Docker or Binder, stop here.

## 4. Module usage

- .android in Saved Messages → Diagnostics → Connect → Status.
- Screenshot, installed third-party package list, Home and Back.
- Reply to a trusted APK (maximum 100 MiB) in Saved Messages with .android, then confirm Install APK.
- Disconnect only disconnects ADB; it does not shut down the Android container.
- Browser streaming, graphical controls and automatic host lifecycle are not implemented in this MVP.

No live VPS, Android boot or Hikka integration test has been performed by the authoring assistant.
