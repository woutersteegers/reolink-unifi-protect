"""Launch settings for the bundled Reolink Baichuan detector."""

import os


def add_reolink_sidecar_options(parser):
    parser.add_argument(
        "--ai-sidecar-profile",
        default="main",
        choices=["main", "sub"],
        help="Baichuan stream the boxes are read from. Doorbells carry them on"
        " the main stream only",
    )
    parser.add_argument(
        "--ai-sidecar-always-on",
        action="store_true",
        help="Keep the sidecar's stream open continuously (about 4.5 Mbit/s for"
        " a doorbell's main stream) instead of only during detections",
    )
    parser.add_argument(
        "--ai-sidecar-path",
        default="/opt/ai-sidecar/index.mjs",
        help="Where the sidecar script lives in the image",
    )


def reolink_sidecar_command(args, enrich_only):
    env = dict(os.environ)
    env.update(
        {
            "CAM_IP": str(args.reolink_ai_host),
            "CAM_USER": str(args.reolink_ai_user),
            "CAM_PASS": str(args.reolink_ai_password),
            "SINK_URL": f"http://127.0.0.1:{args.ai_sink_port}/detections",
            "PROFILE": args.ai_sidecar_profile,
        }
    )
    if enrich_only and not args.ai_sidecar_always_on:
        env["STATE_URL"] = f"http://127.0.0.1:{args.ai_sink_port}/state"
    return ("node", args.ai_sidecar_path), env
