"""Retry launcher for an OCI VM.Standard.A1.Flex (Ampere Arm) instance.

Reads all configuration from environment variables (injected via GitHub Secrets).
Never logs secret values.
"""

from __future__ import annotations

import os
import sys
import time
import urllib.parse
import urllib.request
from typing import Optional

import oci
from oci.exceptions import ConfigFileNotFound, InvalidConfig, ServiceError


ACTIVE_STATES = {"PROVISIONING", "STARTING", "RUNNING", "STOPPING", "STOPPED"}
RETRYABLE_MESSAGES = (
    "out of host capacity",
    "out of capacity",
    "internal error",
    "too many requests",
    "service unavailable",
    "request timed out",
)


def env_str(name: str, default: Optional[str] = None, required: bool = False) -> str:
    value = os.environ.get(name)
    if value is None or not str(value).strip():
        if default is not None and str(default).strip():
            return str(default).strip()
        if required:
            print(f"[ERROR] Missing required environment variable: {name}", file=sys.stderr)
            sys.exit(2)
        return ""
    return str(value).strip()


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        print(f"[ERROR] Environment variable {name} must be an integer, got: {raw!r}", file=sys.stderr)
        sys.exit(2)


def env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


def set_github_output(key: str, value: str) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as fh:
            fh.write(f"{key}={value}\n")


def append_step_summary(markdown: str) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(markdown + "\n")


def notify_telegram(message: str) -> None:
    token = env_str("TELEGRAM_BOT_TOKEN")
    chat_id = env_str("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return
    try:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        data = urllib.parse.urlencode({"chat_id": chat_id, "text": message}).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            print(f"[INFO] Telegram notification sent (HTTP {resp.status}).")
    except Exception as exc:  # pragma: no cover - best-effort notification
        print(f"[WARN] Failed to send Telegram notification: {exc}", file=sys.stderr)


def build_oci_config() -> dict:
    user_ocid = env_str("OCI_USER_OCID", required=True)
    tenancy_ocid = env_str("OCI_TENANCY_OCID", required=True)
    fingerprint = env_str("OCI_FINGERPRINT", required=True)
    region = env_str("OCI_REGION", required=True)

    private_key_content = os.environ.get("OCI_PRIVATE_KEY", "").strip()
    key_file = os.environ.get("OCI_KEY_FILE", "").strip()

    if private_key_content:
        if private_key_content.startswith("sk-"):
            print(
                "[ERROR] OCI_PRIVATE_KEY looks like an 'sk-' bearer API key (e.g. Generative AI / LLM key). "
                "Launching Compute VMs requires an RSA API signing private key in PEM format "
                "(starting with '-----BEGIN PRIVATE KEY-----').",
                file=sys.stderr,
            )
            sys.exit(2)
        # Support literal "\n" escapes if someone pasted a single-line PEM into a secret.
        private_key_content = private_key_content.replace("\\n", "\n")
        if "BEGIN" not in private_key_content or "PRIVATE KEY" not in private_key_content:
            print(
                "[ERROR] OCI_PRIVATE_KEY does not look like a PEM-formatted private key.",
                file=sys.stderr,
            )
            sys.exit(2)
        config = {
            "user": user_ocid,
            "tenancy": tenancy_ocid,
            "fingerprint": fingerprint,
            "region": region,
            "key_content": private_key_content,
        }
    elif key_file:
        config = {
            "user": user_ocid,
            "tenancy": tenancy_ocid,
            "fingerprint": fingerprint,
            "region": region,
            "key_file": key_file,
        }
    else:
        print(
            "[ERROR] Provide either OCI_PRIVATE_KEY (PEM contents) or OCI_KEY_FILE (path to .pem).",
            file=sys.stderr,
        )
        sys.exit(2)

    try:
        oci.config.validate_config(config)
    except (ConfigFileNotFound, InvalidConfig) as exc:
        print(f"[ERROR] Invalid OCI configuration: {exc}", file=sys.stderr)
        sys.exit(2)

    return config


def find_existing_instance(
    compute_client: oci.core.ComputeClient,
    compartment_id: str,
    display_name: str,
) -> Optional[oci.core.models.Instance]:
    instances = oci.pagination.list_call_get_all_results(
        compute_client.list_instances,
        compartment_id=compartment_id,
    ).data
    for inst in instances:
        if inst.display_name == display_name and inst.lifecycle_state in ACTIVE_STATES:
            return inst
    return None


def resolve_ubuntu_2404_arm_image(
    compute_client: oci.core.ComputeClient,
    compartment_id: str,
    shape: str,
) -> oci.core.models.Image:
    images = oci.pagination.list_call_get_all_results(
        compute_client.list_images,
        compartment_id=compartment_id,
        operating_system="Canonical Ubuntu",
        operating_system_version="24.04",
        shape=shape,
        sort_by="TIMECREATED",
        sort_order="DESC",
    ).data

    if not images:
        print(
            f"[ERROR] No Canonical Ubuntu 24.04 image found for shape {shape}. "
            "You can override by setting OCI_IMAGE_OCID.",
            file=sys.stderr,
        )
        sys.exit(2)

    # Prefer standard Ubuntu 24.04 over Minimal builds unless only Minimal exists.
    standard_images = [img for img in images if "minimal" not in (img.display_name or "").lower()]
    return standard_images[0] if standard_images else images[0]


def get_availability_domains(
    identity_client: oci.identity.IdentityClient,
    compartment_id: str,
    configured_ad: str,
) -> list[str]:
    if configured_ad:
        return [ad.strip() for ad in configured_ad.split(",") if ad.strip()]
    ads = identity_client.list_availability_domains(compartment_id=compartment_id).data
    if not ads:
        print("[ERROR] No availability domains returned for this region/compartment.", file=sys.stderr)
        sys.exit(2)
    return [ad.name for ad in ads]


def is_retryable_error(exc: ServiceError) -> bool:
    status = exc.status or 0
    code = (exc.code or "").lower()
    message = (exc.message or "").lower()

    if status == 429 or status >= 500:
        return True
    if code in {"toomanyrequests", "internalerror", "outofcapacity", "limitexceeded"}:
        # Note: LimitExceeded can mean either quota exhausted or temporary capacity issue.
        # Only retry if the message hints at capacity/temporary exhaustion.
        if code == "limitexceeded" and "capacity" not in message:
            return False
        return True
    return any(needle in message for needle in RETRYABLE_MESSAGES)


def main() -> int:
    config = build_oci_config()
    compartment_id = env_str("OCI_COMPARTMENT_OCID", default=config["tenancy"], required=True)
    subnet_id = env_str("OCI_SUBNET_OCID", required=True)
    ssh_public_key = env_str("SSH_PUBLIC_KEY", required=True)

    display_name = env_str("INSTANCE_NAME", default="ubuntu-arm-a1")
    shape = env_str("INSTANCE_SHAPE", default="VM.Standard.A1.Flex")
    ocpus = float(env_int("INSTANCE_OCPUS", 2))
    memory_in_gbs = float(env_int("INSTANCE_MEMORY_GB", 12))
    boot_volume_gb = env_int("BOOT_VOLUME_SIZE_GB", 100)
    boot_volume_vpus = env_int("BOOT_VOLUME_VPUS_PER_GB", 10)
    assign_public_ip = env_bool("ASSIGN_PUBLIC_IP", True)
    configured_ad = env_str("OCI_AVAILABILITY_DOMAIN")
    configured_image_id = env_str("OCI_IMAGE_OCID")

    max_attempts = max(1, env_int("MAX_ATTEMPTS", 1))
    interval_seconds = max(30, env_int("INTERVAL_SECONDS", 120))

    compute_client = oci.core.ComputeClient(config)
    identity_client = oci.identity.IdentityClient(config)

    print(
        f"[INFO] Checking for existing VM '{display_name}' in region {config['region']}..."
    )
    existing = find_existing_instance(compute_client, compartment_id, display_name)
    if existing is not None:
        msg = (
            f"VM already exists: {existing.display_name} "
            f"(state={existing.lifecycle_state}, ocid={existing.id}, ad={existing.availability_domain})"
        )
        print(f"[SUCCESS] {msg}")
        set_github_output("vm_created", "true")
        append_step_summary(
            f"### OCI VM Already Exists\n- **Name:** `{existing.display_name}`\n"
            f"- **State:** `{existing.lifecycle_state}`\n- **AD:** `{existing.availability_domain}`\n"
            f"- **OCID:** `{existing.id}`"
        )
        return 0

    availability_domains = get_availability_domains(identity_client, compartment_id, configured_ad)
    if configured_image_id:
        image_id = configured_image_id
        image_name = configured_image_id
    else:
        image = resolve_ubuntu_2404_arm_image(compute_client, compartment_id, shape)
        image_id = image.id
        image_name = image.display_name

    print(f"[INFO] Target spec: shape={shape}, OCPUs={ocpus}, RAM={memory_in_gbs}GB, "
          f"boot={boot_volume_gb}GB ({boot_volume_vpus} VPU/GB)")
    print(f"[INFO] Image: {image_name}")
    print(f"[INFO] Availability Domains: {', '.join(availability_domains)}")
    print(f"[INFO] Retry plan: max_attempts={max_attempts}, interval={interval_seconds}s")

    for attempt in range(1, max_attempts + 1):
        ad_name = availability_domains[(attempt - 1) % len(availability_domains)]
        ts = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())
        print(f"\n[{ts}] Attempt {attempt}/{max_attempts} in AD '{ad_name}'...")

        launch_details = oci.core.models.LaunchInstanceDetails(
            availability_domain=ad_name,
            compartment_id=compartment_id,
            display_name=display_name,
            shape=shape,
            shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
                ocpus=ocpus,
                memory_in_gbs=memory_in_gbs,
            ),
            source_details=oci.core.models.InstanceSourceViaImageDetails(
                source_type="image",
                image_id=image_id,
                boot_volume_size_in_gbs=boot_volume_gb,
                boot_volume_vpus_per_gb=boot_volume_vpus,
            ),
            create_vnic_details=oci.core.models.CreateVnicDetails(
                subnet_id=subnet_id,
                assign_public_ip=assign_public_ip,
                display_name=f"{display_name}-vnic",
            ),
            metadata={
                "ssh_authorized_keys": ssh_public_key,
            },
            availability_config=oci.core.models.LaunchInstanceAvailabilityConfigDetails(
                recovery_action="RESTORE_INSTANCE",
            ),
        )

        try:
            response = compute_client.launch_instance(launch_details)
            inst = response.data
            msg = (
                f"OCI VM CREATED!\n"
                f"Name: {inst.display_name}\n"
                f"Region: {config['region']}\n"
                f"AD: {inst.availability_domain}\n"
                f"Shape: {shape} ({int(ocpus)} OCPU / {int(memory_in_gbs)} GB RAM)\n"
                f"Boot Volume: {boot_volume_gb} GB ({boot_volume_vpus} VPU/GB)\n"
                f"State: {inst.lifecycle_state}\n"
                f"OCID: {inst.id}"
            )
            print(f"[SUCCESS] {msg}")
            set_github_output("vm_created", "true")
            append_step_summary(
                f"### OCI VM Created\n- **Name:** `{inst.display_name}`\n"
                f"- **Region:** `{config['region']}`\n- **AD:** `{inst.availability_domain}`\n"
                f"- **Shape:** `{shape}` ({int(ocpus)} OCPU / {int(memory_in_gbs)} GB RAM)\n"
                f"- **Boot Volume:** {boot_volume_gb} GB ({boot_volume_vpus} VPU/GB)\n"
                f"- **Image:** `{image_name}`\n- **State:** `{inst.lifecycle_state}`\n"
                f"- **OCID:** `{inst.id}`"
            )
            notify_telegram(msg)
            return 0
        except ServiceError as exc:
            print(f"[WARN] OCI ServiceError (status={exc.status}, code={exc.code}): {exc.message}")
            if not is_retryable_error(exc):
                print("[ERROR] Non-retryable OCI error encountered. Stopping immediately.", file=sys.stderr)
                append_step_summary(
                    f"### Non-Retryable OCI Error\n- **Status:** `{exc.status}`\n"
                    f"- **Code:** `{exc.code}`\n- **Message:** {exc.message}"
                )
                return 1
            if exc.status == 429:
                wait_for = max(interval_seconds, 180)
                print(f"[INFO] Rate-limited (429). Backing off for {wait_for}s...")
            else:
                wait_for = interval_seconds
        except Exception as exc:
            print(f"[WARN] Unexpected error: {exc}", file=sys.stderr)
            wait_for = interval_seconds

        if attempt < max_attempts:
            print(f"[INFO] Waiting {wait_for}s before next attempt...")
            time.sleep(wait_for)

    print("[INFO] No capacity available in this run. Will retry on the next scheduled run.")
    set_github_output("vm_created", "false")
    append_step_summary(
        f"### No Capacity Yet\nTried {max_attempts} attempt(s) for `{display_name}` "
        f"({shape}, {int(ocpus)} OCPU / {int(memory_in_gbs)} GB RAM, {boot_volume_gb} GB @ {boot_volume_vpus} VPU)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
