"""MinerU Tasks API adapter for self-hosted services."""

from pathlib import Path

from paper_plane_x_backend.services.pdf_parser.mineru_tasks import MinerUTasksParser


class LocalMinerUParser(MinerUTasksParser):
    def __init__(self, base_url: str, output_dir: str | Path = "./output") -> None:
        super().__init__(base_url)
        self.output_dir = Path(output_dir)
