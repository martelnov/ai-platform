#!/bin/sh
set -eu

cd /opt/ComfyUI

mkdir -p /workspace/custom_nodes

if [ ! -x /workspace/.venv/bin/python ]; then
    echo "Creating personal Python environment"
    python -m venv --system-site-packages /workspace/.venv
fi

export VIRTUAL_ENV=/workspace/.venv
export PATH="$VIRTUAL_ENV/bin:$PATH"

# The connector and application share a network namespace. Bind only to
# loopback and the actual Tailscale interface, never the Docker bridge.
TAILSCALE_IP="$(python -c '
import fcntl, ipaddress, socket, struct
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
    data = fcntl.ioctl(sock.fileno(), 0x8915, struct.pack("256s", b"tailscale0"))
address = ipaddress.IPv4Address(data[20:24])
if address not in ipaddress.IPv4Network("100.64.0.0/10"):
    raise SystemExit("Unexpected tailscale0 IPv4 address")
print(address)
')"

TLS_DIR=/run/ai-platform/comfyui-tls
if [ ! -r "$TLS_DIR/cert.pem" ] || [ ! -r "$TLS_DIR/key.pem" ]; then
    echo "ComfyUI TLS certificate or private key is missing" >&2
    exit 2
fi

case "${COMFYUI_MODE:-cpu}" in
    cpu)
        echo "ComfyUI: CPU mode"
        set -- --cpu
        ;;
    gpu)
        echo "ComfyUI: GPU mode"
        python -c 'import torch,sys; ok=torch.cuda.is_available(); print("CUDA available:",ok,flush=True); sys.exit(0 if ok else 1)'
        set --
        ;;
    *)
        echo "Invalid COMFYUI_MODE" >&2
        exit 2
        ;;
esac

exec python main.py "$@" \
    --enable-manager \
    --base-directory /workspace \
    --listen "127.0.0.1,$TAILSCALE_IP" \
    --port 8188 \
    --tls-certfile "$TLS_DIR/cert.pem" \
    --tls-keyfile "$TLS_DIR/key.pem" \
    --models-directory /models/user \
    --user-directory /workspace/user \
    --input-directory /workspace/input \
    --output-directory /workspace/output \
    --temp-directory /workspace/temp
