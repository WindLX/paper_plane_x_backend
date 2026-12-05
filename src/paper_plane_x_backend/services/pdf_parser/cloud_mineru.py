"""MinerU official cloud Tasks API adapter."""

from typing import Literal

from paper_plane_x_backend.services.pdf_parser.mineru_tasks import MinerUTasksParser


class CloudMinerUParser(MinerUTasksParser):
    def __init__(
        self,
        api_key: str,
        base_url: str = "https://mineru.net/api",
        ocr_mode: Literal["auto", "txt", "ocr"] = "auto",
    ) -> None:
        super().__init__(base_url, api_key=api_key, ocr_mode=ocr_mode)
