from crossbench_eval.cli import main


def _bundle_selfcheck() -> int:
    """冻结包自检：验证 Arrow/forge-msgs 往返、核心配置结构与 Dora 配置。"""
    import json
    import os
    from pathlib import Path

    import forge_msgs
    import pyarrow

    from crossbench_eval import __version__
    from crossbench_eval.dora.config import DoraNodeConfig
    from crossbench_eval.dora.main import check_config
    from crossbench_eval.dora.messages import (
        encode_envelope,
        make_registration_envelope,
        parse_envelope,
    )

    config_env = os.environ.get("CROSSBENCH_CONFIG")
    config_path = Path(config_env) if config_env else Path("configs/crossbench.yaml")
    config = DoraNodeConfig.load(config_path)
    payload = check_config(config)

    registration = make_registration_envelope(
        config.descriptor_payload()["descriptor"],
        endpoint_instance_id=f"{config.endpoint_id}-selfcheck",
        request_id="selfcheck-register",
    )
    wire = encode_envelope(registration)
    parsed = parse_envelope(wire)
    if (
        parsed.message_type != "endpoint.register"
        or parsed.payload["descriptor"]["endpoint_id"] != config.endpoint_id
    ):
        raise SystemExit("frozen ToolEndpoint Arrow roundtrip failed")

    print(
        json.dumps(
            {
                "version": __version__,
                "pyarrow": pyarrow.__version__,
                "forge_msgs": getattr(forge_msgs, "__version__", "unknown"),
                "tool_message_roundtrip": True,
                "endpoint_id": config.endpoint_id,
                "core_config_valid": payload["core_config_valid"],
                "benchmarks": list(payload["benchmarks"]),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    import sys

    if "--bundle-selfcheck" in sys.argv[1:]:
        raise SystemExit(_bundle_selfcheck())
    raise SystemExit(main())
