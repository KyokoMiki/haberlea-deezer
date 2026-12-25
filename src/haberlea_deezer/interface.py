"""Deezer module interface for Haberlea.

This module provides the main interface for downloading music from Deezer,
supporting MP3 and FLAC formats with Blowfish decryption.
"""

import contextlib
import logging
import re
from enum import Enum, auto
from pathlib import Path
from typing import Any
from urllib.error import HTTPError
from urllib.parse import ParseResult, urljoin, urlparse
from urllib.request import HTTPRedirectHandler, build_opener

from haberlea.plugins.base import ModuleBase
from haberlea.utils.exceptions import (
    InvalidURLError,
    ModuleAPIError,
    ModuleAuthError,
    TemporarySettingsError,
)
from haberlea.utils.models import (
    AlbumInfo,
    ArtistInfo,
    CodecEnum,
    CodecOptions,
    CoverInfo,
    CoverOptions,
    CreditsInfo,
    DownloadEnum,
    DownloadTypeEnum,
    ImageFileTypeEnum,
    LyricsInfo,
    ManualEnum,
    MediaIdentification,
    ModuleController,
    ModuleInformation,
    ModuleModes,
    PlaylistInfo,
    QualityEnum,
    SearchResult,
    Tags,
    TrackDownloadInfo,
    TrackInfo,
)

from .deezer_api import DeezerApi
from .results import ImageRequest, TrackAvailability, TrackCodecInfo

logger = logging.getLogger(__name__)

module_information = ModuleInformation(
    service_name="Deezer",
    module_supported_modes=(
        ModuleModes.download
        | ModuleModes.lyrics
        | ModuleModes.covers
        | ModuleModes.credits
    ),
    global_settings={
        "name": "",
        "region": "",
        "client_id": "447462",
        "client_secret": "a83bf7f38ad2f137e444727cfc3775cf",
        "bf_secret": "g4el58wc0zvf9na1",
        "track_url_key": "jo6aey6haid2Teih",
    },
    session_settings={"email": "", "password": "", "user_arl": ""},
    session_storage_variables=["arl"],
    netlocation_constant=["deezer", "dzr"],
    url_decoding=ManualEnum.manual,
    url_constants={
        "track": DownloadTypeEnum.track,
        "album": DownloadTypeEnum.album,
        "playlist": DownloadTypeEnum.playlist,
        "artist": DownloadTypeEnum.artist,
    },
    test_url="https://www.deezer.com/track/3135556",
)


class ImageType(Enum):
    """Deezer image types for CDN URLs."""

    cover = auto()
    artist = auto()
    playlist = auto()
    user = auto()
    misc = auto()
    talk = auto()


class _ShortLinkRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl) -> None:
        return None


class ModuleInterface(ModuleBase):
    """Deezer module interface implementation.

    Handles authentication, metadata retrieval, and track downloading
    from the Deezer music streaming service.
    """

    def __init__(self, module_controller: ModuleController) -> None:
        """Initialize the Deezer module.

        Args:
            module_controller: Controller providing access to settings and resources.
        """
        super().__init__(module_controller)
        self.settings = module_controller.module_settings
        self.tsc = module_controller.temporary_settings_controller
        self.cover_options = module_controller.haberlea_options.default_cover_options

        # Deezer doesn't support webp
        if self.cover_options.file_type is ImageFileTypeEnum.webp:
            self.cover_options = CoverOptions(
                file_type=ImageFileTypeEnum.jpg,
                resolution=self.cover_options.resolution,
                compression=self.cover_options.compression,
            )

        self.api = DeezerApi(
            client_id=self.settings["client_id"],
            client_secret=self.settings["client_secret"],
            bf_secret=self.settings["bf_secret"],
            track_url_key=self.settings.get("track_url_key", ""),
            restore_session=self._restore_session,
        )

        self._arl = self.settings.get("user_arl", "")
        if not self._arl:
            with contextlib.suppress(FileNotFoundError, TemporarySettingsError):
                saved_arl = self.tsc.read("arl")
                if isinstance(saved_arl, str):
                    self._arl = saved_arl
        if self._arl:
            self.api.set_arl(self._arl)

        self.quality_map: dict[QualityEnum, str] = {
            QualityEnum.MINIMUM: "MP3_128",
            QualityEnum.LOW: "MP3_128",
            QualityEnum.MEDIUM: "MP3_320",
            QualityEnum.HIGH: "MP3_320",
            QualityEnum.LOSSLESS: "FLAC",
            QualityEnum.HIFI: "FLAC_24",
        }

        self.quality_tier = module_controller.haberlea_options.quality_tier
        self.target_format = self.quality_map[self.quality_tier]

    async def close(self) -> None:
        """Close the module and release resources."""
        await self.api.close()

    async def _restore_session(self) -> None:
        await self.login(
            self.settings.get("email", ""), self.settings.get("password", "")
        )

    async def login(self, email: str, password: str) -> None:
        """Authenticate with Deezer.

        Args:
            email: User email address.
            password: User password.

        Raises:
            ModuleAuthError: If authentication fails.
        """
        arl = self._arl

        if arl:
            try:
                await self.api.login_via_arl(arl)
            except (ModuleAPIError, ModuleAuthError):
                if email and password:
                    result = await self.api.login_via_email(email, password)
                    arl = result.arl
                else:
                    raise
        elif email and password:
            result = await self.api.login_via_email(email, password)
            arl = result.arl
        else:
            raise ModuleAuthError(module_name="deezer")

        self._arl = arl
        self.tsc.set("arl", arl)
        self._check_subscription()

    def _check_subscription(self) -> None:
        """Check if target format is available with current subscription."""
        if self.target_format not in self.api.available_formats:
            logger.warning(
                "Deezer: %s is not available with your subscription."
                " Available formats: %s",
                self.target_format,
                ", ".join(self.api.available_formats),
            )

    def custom_url_parse(self, url: str) -> MediaIdentification:
        """Parse a Deezer URL to extract media type and ID.

        Args:
            url: Deezer URL to parse.

        Returns:
            MediaIdentification with parsed info.

        Raises:
            InvalidURLError: If URL cannot be parsed.
        """
        parsed = urlparse(url)

        if parsed.hostname == "link.deezer.com":
            parsed = self._resolve_short_link(url)
        if parsed.hostname == "dzr.page.link":
            raise InvalidURLError(url, "Short links not supported")

        path_match = re.match(
            r"^/(?:[a-z]{2}/)?(track|album|artist|playlist)/(\d+)/?$",
            parsed.path,
        )

        if not path_match:
            raise InvalidURLError(url, "Invalid Deezer URL format")

        media_type = DownloadTypeEnum[path_match.group(1)]
        media_id = path_match.group(2)

        return MediaIdentification(
            media_type=media_type,
            media_id=media_id,
            original_url=url,
        )

    def _resolve_short_link(self, url: str) -> ParseResult:
        opener = build_opener(_ShortLinkRedirectHandler())
        parsed = urlparse(url)
        for _ in range(5):
            if parsed.scheme not in ("http", "https") or (
                parsed.netloc.lower() != "link.deezer.com"
            ):
                raise InvalidURLError(url, "Invalid Deezer short-link URL")

            target = parsed.geturl()
            try:
                with opener.open(target, timeout=5):
                    raise InvalidURLError(url, "Deezer short link did not redirect")
            except HTTPError as e:
                with e:
                    location = e.headers.get("Location")
                    if e.code not in (301, 302, 303, 307, 308) or not location:
                        raise InvalidURLError(
                            url, "Deezer short link did not redirect"
                        ) from e
            except (OSError, ValueError) as e:
                raise InvalidURLError(url, "Could not resolve Deezer short link") from e

            try:
                parsed = urlparse(urljoin(target, location))
                host = parsed.hostname or ""
            except ValueError as e:
                raise InvalidURLError(url, "Invalid short-link redirect") from e
            if parsed.scheme not in ("http", "https") or not (
                host == "deezer.com" or host.endswith(".deezer.com")
            ):
                raise InvalidURLError(url, "Short link did not redirect to Deezer")
            if host != "link.deezer.com":
                return parsed

        raise InvalidURLError(url, "Too many Deezer short-link redirects")

    def _get_image_url(self, request: ImageRequest) -> str:
        """Generate Deezer CDN image URL.

        Args:
            request: Image request parameters.

        Returns:
            CDN image URL string.
        """
        resolution = min(request.resolution, 3000)

        # Always request uncompressed (quality=100) from CDN; any compression
        # is handled locally by the core's _process_artwork per main_compression.
        if request.file_type == ImageFileTypeEnum.jpg:
            filename = f"{resolution}x0-000000-100-0-0.jpg"
        else:
            filename = f"{resolution}x0-none-100-0-0.png"

        return (
            f"https://cdn-images.dzcdn.net/images/"
            f"{request.img_type}/{request.md5_hash}/{filename}"
        )

    def _track_payload(self, track: dict[str, Any]) -> dict[str, Any]:
        """Extract song data from a gateway or prefetched payload."""
        t_data = track.get("DATA", track)
        return t_data.get("FALLBACK", t_data)

    def _build_track_tags(
        self,
        t_data: dict[str, Any],
        page_data: dict[str, Any],
        album_tags: dict[str, Any],
    ) -> Tags:
        """Build Tags object from track data.

        Args:
            t_data: Track data dictionary.
            page_data: Full song payload from the track page.
            album_tags: Release metadata from the album page.

        Returns:
            Tags object with metadata.
        """
        return Tags(
            track_number=int(t_data.get("TRACK_NUMBER", 0)) or None,
            copyright=(
                t_data.get("COPYRIGHT")
                or page_data.get("COPYRIGHT")
                or album_tags.get("copyright")
            ),
            isrc=t_data.get("ISRC"),
            disc_number=int(t_data.get("DISK_NUMBER", 0)) or None,
            replay_gain=float(t_data["GAIN"]) if t_data.get("GAIN") else None,
            album_artist=album_tags.get("album_artist"),
            upc=album_tags.get("upc"),
            release_date=(
                album_tags.get("release_date")
                or t_data.get("PHYSICAL_RELEASE_DATE")
                or page_data.get("PHYSICAL_RELEASE_DATE")
                or t_data.get("DIGITAL_RELEASE_DATE")
                or page_data.get("DIGITAL_RELEASE_DATE")
            ),
            total_tracks=album_tags.get("total_tracks"),
            total_discs=album_tags.get("total_discs"),
            label=album_tags.get("label"),
            genres=album_tags.get("genres"),
        )

    def _check_track_availability(
        self, t_data: dict[str, Any], audio_format: str, is_user_uploaded: bool
    ) -> TrackAvailability:
        """Check track availability and determine format.

        Args:
            t_data: Track data dictionary.
            audio_format: Requested audio format.
            is_user_uploaded: Whether track is user-uploaded.

        Returns:
            TrackAvailability with final format and optional error message.
        """
        error: str | None = None

        if is_user_uploaded:
            rights = t_data.get("RIGHTS", {})
            if not rights.get("STREAM_ADS_AVAILABLE"):
                error = "Cannot download track uploaded by another user"
            return TrackAvailability(audio_format=audio_format, fallback_id=error)

        # Find best available format
        available_format = self._find_available_format(t_data, audio_format)
        final_format = available_format or "MP3_128"

        # Check country availability
        countries = t_data.get("AVAILABLE_COUNTRIES", {}).get("STREAM_ADS", [])
        if countries and self.api.country not in countries:
            error = f"Track not available in {self.api.country}"
        elif final_format not in self.api.available_formats:
            error = f"Format {final_format} not available with your subscription"

        return TrackAvailability(audio_format=final_format, fallback_id=error)

    def _get_track_artists(self, t_data: dict[str, Any]) -> list[str]:
        """Extract artist names from track data.

        Args:
            t_data: Track data dictionary.

        Returns:
            List of artist names.
        """
        if "ARTISTS" in t_data:
            return [a["ART_NAME"] for a in t_data["ARTISTS"]]
        return [t_data.get("ART_NAME", "Unknown")]

    def _calculate_track_codec_bitrate(self, audio_format: str) -> TrackCodecInfo:
        """Determine codec and bitrate from audio format.

        Args:
            audio_format: Audio format string.

        Returns:
            TrackCodecInfo with codec and bitrate.
        """
        codec_map = {
            "MP3_MISC": CodecEnum.MP3,
            "MP3_128": CodecEnum.MP3,
            "MP3_320": CodecEnum.MP3,
            "FLAC": CodecEnum.FLAC,
            "FLAC_24": CodecEnum.FLAC,
        }
        codec = codec_map.get(audio_format, CodecEnum.MP3)

        bitrate_map = {
            "MP3_MISC": None,
            "MP3_128": 128,
            "MP3_320": 320,
            "FLAC": 1411,
        }
        bitrate = bitrate_map.get(audio_format)

        return TrackCodecInfo(codec=codec, bitrate=bitrate)

    async def get_track_info(
        self,
        track_id: str,
        quality_tier: QualityEnum,
        codec_options: CodecOptions,
        data: dict[str, Any] | None = None,
    ) -> TrackInfo:
        """Get track information and metadata.

        Args:
            track_id: Track identifier.
            quality_tier: Desired audio quality.
            codec_options: Codec preference options.
            data: Optional pre-fetched track data.

        Returns:
            TrackInfo with metadata and download information.
        """
        if data is None:
            data = {}

        is_user_uploaded = int(track_id) < 0
        audio_format = (
            self.quality_map[quality_tier] if not is_user_uploaded else "MP3_MISC"
        )

        cached_track = data.get(track_id)
        if is_user_uploaded:
            track = (
                cached_track
                if cached_track is not None
                else await self.api.get_track_data(track_id)
            )
        else:
            track = await self.api.get_track(track_id)
        page_data = self._track_payload(track)
        t_data = (
            self._track_payload(cached_track) if cached_track is not None else page_data
        )
        album_tags = (cached_track or {}).get("_album_tags", {})
        tags = self._build_track_tags(t_data, page_data, album_tags)

        # Check availability and determine format
        availability = self._check_track_availability(
            t_data, audio_format, is_user_uploaded
        )
        audio_format = availability.audio_format
        error = availability.fallback_id

        # Map format to codec and bitrate
        codec_info = self._calculate_track_codec_bitrate(audio_format)
        codec = codec_info.codec
        bitrate = codec_info.bitrate

        stream_track_id = t_data["SNG_ID"]
        track_token = t_data.get("TRACK_TOKEN", "")
        track_token_expiry = float(t_data.get("TRACK_TOKEN_EXPIRE", 0))
        sample_rate = 44.1
        bit_depth = 24 if audio_format == "FLAC_24" else 16
        if codec is CodecEnum.FLAC and error is None:
            stream_info = await self.api.probe_flac_stream_info(
                stream_track_id, track_token, track_token_expiry, audio_format
            )
            if stream_info is not None:
                sample_rate = stream_info.sample_rate / 1000
                bit_depth = stream_info.bit_depth

        # Build track name
        track_name = t_data.get("SNG_TITLE", "")
        if t_data.get("VERSION"):
            track_name = f"{track_name} {t_data['VERSION']}"

        # Get artists
        artists = self._get_track_artists(t_data)

        # Cover URL
        cover_url = self._get_image_url(
            ImageRequest(
                md5_hash=t_data.get("ALB_PICTURE", ""),
                img_type=ImageType.cover.name,
                file_type=ImageFileTypeEnum.jpg,
                resolution=self.cover_options.resolution,
            )
        )

        # Release year
        release_year: int = 0
        if tags.release_date:
            with contextlib.suppress(ValueError, IndexError):
                release_year = int(tags.release_date.split("-")[0])

        return TrackInfo(
            name=track_name,
            album_id=str(t_data.get("ALB_ID", "")),
            album=t_data.get("ALB_TITLE", ""),
            artists=artists,
            tags=tags,
            codec=codec,
            cover_url=cover_url,
            release_year=release_year,
            explicit=t_data.get("EXPLICIT_LYRICS") == "1",
            artist_id=str(t_data.get("ART_ID", "")),
            bit_depth=bit_depth,
            sample_rate=sample_rate,
            bitrate=bitrate,
            download_data={
                "track_id": stream_track_id,
                "track_token": track_token,
                "track_token_expiry": track_token_expiry,
                "format": audio_format,
            },
            cover_data={"md5": t_data.get("ALB_PICTURE", "")},
            credits_data={"contributors": t_data.get("SNG_CONTRIBUTORS")},
            lyrics_data={
                "lyrics": track.get("LYRICS") if not is_user_uploaded else None
            },
            error=error,
        )

    def _find_available_format(
        self, track_data: dict[str, Any], target_format: str
    ) -> str | None:
        """Find the best available format for a track.

        Args:
            track_data: Track data dictionary.
            target_format: Desired format.

        Returns:
            Best available format string, or None if none available.
        """
        formats_priority = ["FLAC_24", "FLAC", "MP3_320", "MP3_128"]

        # Start from target format
        try:
            start_idx = formats_priority.index(target_format)
        except ValueError:
            start_idx = 0

        for fmt in formats_priority[start_idx:]:
            filesize_key = f"FILESIZE_{fmt}"
            if track_data.get(filesize_key) not in (None, "", "0", 0):
                return fmt

        return None

    async def get_track_download(
        self,
        target_path: Path,
        url: str = "",
        data: dict[str, Any] | None = None,
    ) -> TrackDownloadInfo:
        """Download and decrypt a track.

        Args:
            target_path: Target file path for the download.
            url: Unused for Deezer (URL is fetched dynamically).
            data: Download data containing track_id, track_token, etc.

        Returns:
            TrackDownloadInfo with download result.
        """
        if data is None:
            raise ValueError("Download data is required for Deezer tracks")

        track_id = data["track_id"]
        track_token = data["track_token"]
        track_token_expiry = data["track_token_expiry"]
        audio_format = data["format"]

        # Get streaming URL
        stream_url = await self.api.get_track_url(
            track_id, track_token, track_token_expiry, audio_format
        )

        # Download and decrypt directly to target path
        await self.api.download_and_decrypt_track(
            track_id, stream_url, target_path, self.api.session
        )

        return TrackDownloadInfo(download_type=DownloadEnum.DIRECT)

    async def get_album_info(
        self, album_id: str, data: dict[str, Any] | None = None
    ) -> AlbumInfo:
        """Get album information and track list.

        Args:
            album_id: Album identifier.
            data: Optional pre-fetched album data.

        Returns:
            AlbumInfo with metadata and track list.
        """
        if data is None:
            data = {}

        album = data.get(album_id) or await self.api.get_album(album_id)
        a_data = album["DATA"]

        # Get genres
        genres = await self.api.get_album_genres(album_id)

        # Determine cover type (placeholder images can't be PNG)
        cover_type = (
            self.cover_options.file_type
            if a_data.get("ALB_PICTURE")
            else ImageFileTypeEnum.jpg
        )

        # Get track list
        tracks_data = album.get("SONGS", {}).get("data", [])
        tracks = [str(t["SNG_ID"]) for t in tracks_data]

        # Calculate totals
        total_tracks = int(tracks_data[-1]["TRACK_NUMBER"]) if tracks_data else 0
        total_discs = int(tracks_data[-1]["DISK_NUMBER"]) if tracks_data else 0

        # Release date
        release_date = (
            a_data.get("ORIGINAL_RELEASE_DATE")
            or a_data.get("PHYSICAL_RELEASE_DATE")
            or a_data.get("DIGITAL_RELEASE_DATE")
        )
        release_year = int(release_date.split("-")[0]) if release_date else 0

        # Cover URL
        cover_url = self._get_image_url(
            ImageRequest(
                md5_hash=a_data.get("ALB_PICTURE", ""),
                img_type=ImageType.cover.name,
                file_type=cover_type,
                resolution=self.cover_options.resolution,
            )
        )

        # Build track data for passing to get_track_info
        track_data: dict[str, Any] = {}
        album_tags = {
            "total_tracks": total_tracks,
            "total_discs": total_discs,
            "upc": a_data.get("UPC"),
            "label": a_data.get("LABEL_NAME"),
            "album_artist": a_data.get("ART_NAME"),
            "copyright": a_data.get("COPYRIGHT") or a_data.get("PRODUCER_LINE"),
            "release_date": release_date,
            "genres": genres,
        }

        for t in tracks_data:
            tid = str(t["SNG_ID"])
            track_data[tid] = {**t, "_album_tags": album_tags}

        return AlbumInfo(
            name=a_data.get("ALB_TITLE", ""),
            artist=a_data.get("ART_NAME", ""),
            tracks=tracks,
            release_year=release_year,
            explicit=a_data.get("EXPLICIT_ALBUM_CONTENT", {}).get(
                "EXPLICIT_LYRICS_STATUS", 0
            )
            in (1, 4),
            artist_id=str(a_data.get("ART_ID", "")),
            upc=a_data.get("UPC"),
            cover_url=cover_url,
            cover_type=cover_type,
            track_data=track_data,
        )

    async def get_playlist_info(
        self, playlist_id: str, data: dict[str, Any] | None = None
    ) -> PlaylistInfo:
        """Get playlist information and track list.

        Args:
            playlist_id: Playlist identifier.
            data: Optional pre-fetched playlist data.

        Returns:
            PlaylistInfo with metadata and track list.
        """
        if data is None:
            data = {}

        playlist = data.get(playlist_id) or await self.api.get_playlist(
            playlist_id, -1, 0
        )
        p_data = playlist["DATA"]

        # Determine cover type
        cover_type = (
            self.cover_options.file_type
            if p_data.get("PLAYLIST_PICTURE")
            else ImageFileTypeEnum.jpg
        )

        # Get tracks
        tracks_data = playlist.get("SONGS", {}).get("data", [])
        tracks = [str(t["SNG_ID"]) for t in tracks_data]

        # Build track data for user-uploaded tracks
        track_data: dict[str, Any] = {}
        for t in tracks_data:
            if int(t["SNG_ID"]) < 0:
                track_data[str(t["SNG_ID"])] = t

        # Cover URL
        cover_url = self._get_image_url(
            ImageRequest(
                md5_hash=p_data.get("PLAYLIST_PICTURE", ""),
                img_type=ImageType.playlist.name,
                file_type=cover_type,
                resolution=self.cover_options.resolution,
            )
        )

        return PlaylistInfo(
            name=p_data.get("TITLE", ""),
            creator=p_data.get("PARENT_USERNAME", ""),
            tracks=tracks,
            release_year=int(p_data.get("DATE_ADD", "0000")[:4]),
            creator_id=str(p_data.get("PARENT_USER_ID", "")),
            cover_url=cover_url,
            cover_type=cover_type,
            description=p_data.get("DESCRIPTION"),
            track_data=track_data if track_data else None,
        )

    async def get_artist_info(
        self, artist_id: str, get_credited_albums: bool = False
    ) -> ArtistInfo:
        """Get artist information and discography.

        Args:
            artist_id: Artist identifier.
            get_credited_albums: Whether to include credited albums.

        Returns:
            ArtistInfo with metadata and album list.
        """
        name = await self.api.get_artist_name(artist_id)
        albums = await self.api.get_artist_album_ids(
            artist_id, 0, -1, get_credited_albums
        )

        return ArtistInfo(name=name, albums=albums)

    async def get_track_credits(
        self, track_id: str, data: dict[str, Any] | None = None
    ) -> list[CreditsInfo]:
        """Get track credits/contributors.

        Args:
            track_id: Track identifier.
            data: Optional pre-fetched credits data.

        Returns:
            List of CreditsInfo objects.
        """
        if int(track_id) < 0:
            return []

        if data is None:
            data = {}

        contributors = data.get("contributors")
        if contributors is None:
            contributors = await self.api.get_track_contributors(track_id)

        if not contributors:
            return []

        # Remove redundant artist credit
        contributors.pop("artist", None)

        return [CreditsInfo(type=k, names=v) for k, v in contributors.items()]

    async def get_track_cover(
        self,
        track_id: str,
        cover_options: CoverOptions,
        data: dict[str, Any] | None = None,
    ) -> CoverInfo:
        """Get track cover image.

        Args:
            track_id: Track identifier.
            cover_options: Cover image options.
            data: Optional pre-fetched cover data.

        Returns:
            CoverInfo with URL and file type.
        """
        if data is None:
            data = {}

        cover_md5 = data.get("md5")
        if cover_md5 is None:
            cover_md5 = await self.api.get_track_cover(track_id)

        # Placeholder images can't be PNG, and Deezer doesn't support webp
        file_type = cover_options.file_type
        if not cover_md5 or file_type == ImageFileTypeEnum.webp:
            file_type = ImageFileTypeEnum.jpg

        url = self._get_image_url(
            ImageRequest(
                md5_hash=cover_md5,
                img_type=ImageType.cover.name,
                file_type=file_type,
                resolution=cover_options.resolution,
            )
        )

        return CoverInfo(url=url, file_type=file_type)

    async def get_track_lyrics(
        self, track_id: str, data: dict[str, Any] | None = None
    ) -> LyricsInfo:
        """Get track lyrics.

        Args:
            track_id: Track identifier.
            data: Optional pre-fetched lyrics data.

        Returns:
            LyricsInfo with embedded and synced lyrics.
        """
        if int(track_id) < 0:
            return LyricsInfo()

        if data is None:
            data = {}

        lyrics = data.get("lyrics")
        if lyrics is None:
            try:
                lyrics = await self.api.get_track_lyrics(track_id)
            except Exception:
                return LyricsInfo()

        if not lyrics:
            return LyricsInfo()

        # Build synced lyrics from JSON
        synced_text: str | None = None
        if "LYRICS_SYNC_JSON" in lyrics:
            lines: list[str] = []
            for line in lyrics["LYRICS_SYNC_JSON"]:
                if "lrc_timestamp" in line:
                    lines.append(f"{line['lrc_timestamp']}{line['line']}")
                else:
                    lines.append("")
            synced_text = "\n".join(lines)

        return LyricsInfo(
            embedded=lyrics.get("LYRICS_TEXT"),
            synced=synced_text,
        )

    async def search(
        self,
        query_type: DownloadTypeEnum,
        query: str,
        track_info: TrackInfo | None = None,
        limit: int = 10,
    ) -> list[SearchResult]:
        """Search for content on Deezer.

        Args:
            query_type: Type of content to search for.
            query: Search query string.
            track_info: Optional track info for ISRC-based search.
            limit: Maximum number of results.

        Returns:
            List of SearchResult objects.
        """
        results: list[dict[str, Any]] = []

        # Try ISRC search first for tracks
        if track_info and track_info.tags.isrc:
            try:
                isrc_result = await self.api.get_track_by_isrc(track_info.tags.isrc)
                results = [isrc_result]
            except Exception as e:
                logger.warning("ISRC search failed: %s", e)

        if not results:
            search_data = await self.api.search(query, query_type.name, 0, limit)
            results = search_data.get("data", [])

        return self._format_search_results(query_type, results)

    def _format_search_results(
        self, query_type: DownloadTypeEnum, results: list[dict[str, Any]]
    ) -> list[SearchResult]:
        """Format raw search results into SearchResult objects.

        Args:
            query_type: Type of content searched.
            results: Raw search results.

        Returns:
            List of formatted SearchResult objects.
        """
        formatted: list[SearchResult] = []

        for item in results:
            if query_type == DownloadTypeEnum.track:
                name = item.get("SNG_TITLE", "")
                if item.get("VERSION"):
                    name = f"{name} {item['VERSION']}"

                artists = (
                    [a["ART_NAME"] for a in item.get("ARTISTS", [])]
                    if "ARTISTS" in item
                    else [item.get("ART_NAME", "")]
                )

                formatted.append(
                    SearchResult(
                        result_id=str(item.get("SNG_ID", "")),
                        name=name,
                        artists=artists,
                        explicit=item.get("EXPLICIT_LYRICS") == "1",
                        additional=[item.get("ALB_TITLE", "")],
                    )
                )

            elif query_type == DownloadTypeEnum.album:
                artists = (
                    [a["ART_NAME"] for a in item.get("ARTISTS", [])]
                    if "ARTISTS" in item
                    else [item.get("ART_NAME", "")]
                )

                release_date = item.get("PHYSICAL_RELEASE_DATE", "")
                year = release_date.split("-")[0] if release_date else None

                formatted.append(
                    SearchResult(
                        result_id=str(item.get("ALB_ID", "")),
                        name=item.get("ALB_TITLE", ""),
                        artists=artists,
                        year=year,
                        explicit=item.get("EXPLICIT_ALBUM_CONTENT", {}).get(
                            "EXPLICIT_LYRICS_STATUS", 0
                        )
                        in (1, 4),
                        additional=[str(item.get("NUMBER_TRACK", ""))],
                    )
                )

            elif query_type == DownloadTypeEnum.artist:
                formatted.append(
                    SearchResult(
                        result_id=str(item.get("ART_ID", "")),
                        name=item.get("ART_NAME", ""),
                    )
                )

            elif query_type == DownloadTypeEnum.playlist:
                formatted.append(
                    SearchResult(
                        result_id=str(item.get("PLAYLIST_ID", "")),
                        name=item.get("TITLE", ""),
                        artists=[item.get("PARENT_USERNAME", "")],
                        additional=[str(item.get("NB_SONG", ""))],
                    )
                )

        return formatted
