import math

import torch

from comfy.utils import common_upscale
from comfy_api.latest import IO
from comfy_api_nodes.apis.bytedance import (
    Seedance2TaskCreationRequest,
    TaskCreationResponse,
    TaskImageContent,
    TaskImageContentUrl,
    TaskStatusResponse,
    TaskTextContent,
)
from comfy_api_nodes.nodes_bytedance import (
    BYTEPLUS_SEEDANCE2_TASK_STATUS_ENDPOINT,
    BYTEPLUS_TASK_ENDPOINT,
    SEEDANCE_MODELS,
    _prepare_seedance_image,
    _seedance2_price_extractor,
    _seedance_virtual_library_upload_image_asset,
)
from comfy_api_nodes.util import (
    ApiEndpoint,
    download_url_to_video_output,
    poll_op,
    sync_op,
    validate_string,
)


def _seedance2_inputs(resolutions: list[str], default_ratio: str = "adaptive") -> list:
    return [
        IO.String.Input(
            "prompt",
            default="",
            multiline=True,
            tooltip="Text prompt for Seedance 2.0 video generation.",
        ),
        IO.Combo.Input(
            "resolution",
            options=resolutions,
            default="720p" if "720p" in resolutions else resolutions[0],
            tooltip="Resolution of the output video.",
        ),
        IO.Combo.Input(
            "ratio",
            options=["16:9", "4:3", "1:1", "3:4", "9:16", "21:9", "adaptive"],
            default=default_ratio,
            tooltip="Aspect ratio of the output video.",
        ),
        IO.Int.Input(
            "duration",
            default=7,
            min=4,
            max=15,
            step=1,
            display_mode=IO.NumberDisplay.slider,
            tooltip="Duration of the output video in seconds.",
        ),
        IO.Boolean.Input(
            "generate_audio",
            default=True,
            tooltip="Enable audio generation for the output video.",
        ),
    ]


def _optional_image(name: str, tooltip: str):
    return IO.Image.Input(name, optional=True, tooltip=tooltip)


class Seedance2AllReferenceVideo(IO.ComfyNode):
    """Seedance 2.0 reference-to-video node with 8 person and 7 background slots.

    Seedance 2.0's official reference endpoint accepts up to 9 image references.
    This node keeps up to 8 person references as separate images, then packs the
    background references into one contact sheet when the request would exceed
    that official limit.
    """

    @classmethod
    def define_schema(cls):
        return IO.Schema(
            node_id="Seedance2AllReferenceVideo",
            display_name="Seedance 2.0 All Reference Video (8 Person + 7 BG)",
            category="partner/video/ByteDance",
            description=(
                "Generate video using Seedance 2.0 with up to 8 person reference images "
                "and 7 background reference images. Backgrounds are automatically packed "
                "to stay within Seedance 2.0's official 9-image reference limit."
            ),
            inputs=[
                IO.DynamicCombo.Input(
                    "model",
                    options=[
                        IO.DynamicCombo.Option(
                            "Seedance 2.0",
                            _seedance2_inputs(["480p", "720p", "1080p", "4k"]),
                        ),
                        IO.DynamicCombo.Option(
                            "Seedance 2.0 Fast",
                            _seedance2_inputs(["480p", "720p"]),
                        ),
                        IO.DynamicCombo.Option(
                            "Seedance 2.0 Mini",
                            _seedance2_inputs(["480p", "720p"]),
                        ),
                    ],
                    tooltip="Seedance 2.0 for maximum quality; Fast/Mini for faster, lower-cost generation.",
                ),
                _optional_image("person_1", "Person reference 1."),
                _optional_image("person_2", "Person reference 2."),
                _optional_image("person_3", "Person reference 3."),
                _optional_image("person_4", "Person reference 4."),
                _optional_image("person_5", "Person reference 5."),
                _optional_image("person_6", "Person reference 6."),
                _optional_image("person_7", "Person reference 7."),
                _optional_image("person_8", "Person reference 8."),
                _optional_image("background_1", "Background/environment reference 1."),
                _optional_image("background_2", "Background/environment reference 2."),
                _optional_image("background_3", "Background/environment reference 3."),
                _optional_image("background_4", "Background/environment reference 4."),
                _optional_image("background_5", "Background/environment reference 5."),
                _optional_image("background_6", "Background/environment reference 6."),
                _optional_image("background_7", "Background/environment reference 7."),
                IO.Int.Input(
                    "seed",
                    default=0,
                    min=0,
                    max=2147483647,
                    step=1,
                    display_mode=IO.NumberDisplay.number,
                    control_after_generate=True,
                    tooltip="Seed controls whether the node should re-run; Seedance results remain non-deterministic.",
                ),
                IO.Boolean.Input(
                    "watermark",
                    default=False,
                    tooltip="Whether to add a watermark to the video.",
                    advanced=True,
                ),
            ],
            outputs=[
                IO.Video.Output(),
            ],
            hidden=[
                IO.Hidden.auth_token_comfy_org,
                IO.Hidden.api_key_comfy_org,
                IO.Hidden.unique_id,
            ],
            is_api_node=True,
            price_badge=IO.PriceBadge(
                depends_on=IO.PriceBadgeDepends(widgets=["model", "model.resolution", "model.duration"]),
                expr="""
                (
                  $rate480 := 10044;
                  $rate720 := 21600;
                  $rate1080 := 48800;
                  $rate4k := 195200;
                  $m := widgets.model;
                  $res := $lookup(widgets, "model.resolution");
                  $dur := $lookup(widgets, "model.duration");
                  $pricePer1K := $res = "4k"    ? 0.00572 :
                                 $res = "1080p" ? 0.011011 :
                                 $contains($m, "mini") ? 0.005005 :
                                 $contains($m, "fast") ? 0.008008 : 0.01001;
                  $rate := $res = "4k"    ? $rate4k :
                           $res = "1080p" ? $rate1080 :
                           $res = "720p"  ? $rate720 :
                                            $rate480;
                  $cost := $dur * $rate * $pricePer1K / 1000;
                  {"type": "usd", "usd": $cost, "format": {"approximate": true}}
                )
                """,
            ),
        )

    @classmethod
    async def execute(
        cls,
        model: dict,
        person_1=None,
        person_2=None,
        person_3=None,
        person_4=None,
        person_5=None,
        person_6=None,
        person_7=None,
        person_8=None,
        background_1=None,
        background_2=None,
        background_3=None,
        background_4=None,
        background_5=None,
        background_6=None,
        background_7=None,
        seed: int = 0,
        watermark: bool = False,
    ) -> IO.NodeOutput:
        validate_string(model["prompt"], strip_whitespace=True, min_length=1)

        person_images = [
            image
            for image in (person_1, person_2, person_3, person_4, person_5, person_6, person_7, person_8)
            if image is not None
        ]
        background_images = [
            image
            for image in (
                background_1,
                background_2,
                background_3,
                background_4,
                background_5,
                background_6,
                background_7,
            )
            if image is not None
        ]

        if not person_images and not background_images:
            raise ValueError("At least one person or background reference image is required.")

        prepared_persons = [_prepare_seedance_image(image) for image in person_images]
        prepared_backgrounds = [_prepare_seedance_image(image) for image in background_images]

        packed_images, prompt_suffix = _pack_reference_images(prepared_persons, prepared_backgrounds)
        prompt_text = _build_prompt(model["prompt"], len(prepared_persons), len(prepared_backgrounds), prompt_suffix)

        content = [TaskTextContent(text=prompt_text)]
        for index, image in enumerate(packed_images, 1):
            content.append(
                TaskImageContent(
                    image_url=TaskImageContentUrl(
                        url=await _seedance_virtual_library_upload_image_asset(
                            cls,
                            image,
                            wait_label=f"Uploading reference image {index}",
                        )
                    ),
                    role="reference_image",
                )
            )

        model_id = SEEDANCE_MODELS[model["model"]]
        initial_response = await sync_op(
            cls,
            ApiEndpoint(path=BYTEPLUS_TASK_ENDPOINT, method="POST"),
            data=Seedance2TaskCreationRequest(
                model=model_id,
                content=content,
                generate_audio=model["generate_audio"],
                resolution=model["resolution"],
                ratio=model["ratio"],
                duration=model["duration"],
                seed=seed,
                watermark=watermark,
            ),
            response_model=TaskCreationResponse,
        )
        response = await poll_op(
            cls,
            ApiEndpoint(path=f"{BYTEPLUS_SEEDANCE2_TASK_STATUS_ENDPOINT}/{initial_response.id}"),
            response_model=TaskStatusResponse,
            status_extractor=lambda r: r.status,
            price_extractor=_seedance2_price_extractor(model_id, has_video_input=False, resolution=model["resolution"]),
            poll_interval=9,
        )
        return IO.NodeOutput(await download_url_to_video_output(response.content.video_url))


def _pack_reference_images(person_images: list[torch.Tensor], background_images: list[torch.Tensor]):
    packed = list(person_images)
    suffix_lines = []

    if person_images:
        first = 1
        last = len(person_images)
        suffix_lines.append(
            f"Images {first}-{last} are person references. Preserve each person's identity, facial features, "
            "body proportions, wardrobe cues, and consistency across the video."
        )

    if not background_images:
        return packed, "\n".join(suffix_lines)

    remaining_slots = 9 - len(packed)
    if remaining_slots <= 0:
        raise ValueError("Seedance 2.0 supports at most 9 packed reference images; reduce person references to add backgrounds.")

    if len(background_images) <= remaining_slots:
        bg_start = len(packed) + 1
        packed.extend(background_images)
        bg_end = len(packed)
        suffix_lines.append(
            f"Images {bg_start}-{bg_end} are background/environment references. Use them for setting, lighting, "
            "materials, composition, and atmosphere."
        )
        return packed, "\n".join(suffix_lines)

    sheet = _make_contact_sheet(background_images)
    packed.append(sheet)
    suffix_lines.append(
        f"Image {len(packed)} is a contact sheet containing {len(background_images)} background references "
        "arranged left-to-right, top-to-bottom. Use those cells only as environment, lighting, material, "
        "and composition references; do not render the contact sheet grid or borders in the final video."
    )
    return packed, "\n".join(suffix_lines)


def _build_prompt(prompt: str, person_count: int, background_count: int, suffix: str) -> str:
    header = (
        "Use Seedance 2.0 all-reference mode. Follow the user's prompt while using the supplied "
        f"{person_count} person reference image(s) and {background_count} background reference image(s)."
    )
    parts = [prompt.strip(), header]
    if suffix:
        parts.append(suffix)
    parts.append("Prioritize coherent motion, stable subjects, natural camera movement, and reference consistency.")
    return "\n\n".join(parts)


def _make_contact_sheet(images: list[torch.Tensor], columns: int = 3, tile_size: int = 512, gap: int = 16) -> torch.Tensor:
    rows = max(1, math.ceil(len(images) / columns))
    height = rows * tile_size + (rows + 1) * gap
    width = columns * tile_size + (columns + 1) * gap
    sheet = torch.full((1, height, width, 3), 0.08, dtype=torch.float32, device="cpu")

    for index, image in enumerate(images):
        row = index // columns
        col = index % columns
        y = gap + row * (tile_size + gap)
        x = gap + col * (tile_size + gap)
        tile = _resize_image(image, tile_size, tile_size).to(device="cpu", dtype=torch.float32).clamp(0, 1)
        sheet[:, y : y + tile_size, x : x + tile_size, :] = tile[:, :, :, :3]

    return sheet


def _resize_image(image: torch.Tensor, width: int, height: int) -> torch.Tensor:
    image = image[:1, :, :, :3].to(dtype=torch.float32)
    return common_upscale(image.movedim(-1, 1), width, height, "lanczos", crop="center").movedim(1, -1)
