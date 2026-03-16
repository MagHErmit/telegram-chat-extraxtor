"""Downloads media from telegram."""

import asyncio
import logging
import os
import pathlib
from datetime import date, datetime, timezone
from typing import List, Optional, Tuple, Union

import yaml
from rich.logging import RichHandler
from telethon import TelegramClient
from telethon.errors import FileReferenceExpiredError
from telethon.tl.types import (
    Document,
    Message,
    MessageMediaDocument,
    MessageMediaPhoto,
    Photo, MessageMediaWebPage,
)
from tqdm import tqdm

from utils.file_management import get_next_name, manage_duplicate_file
from utils.log import LogFilter
from utils.meta import APP_VERSION, DEVICE_MODEL, LANG_CODE, SYSTEM_VERSION, print_meta
from utils.updates import check_for_updates

logging.basicConfig(
    level=logging.INFO,
    format="%(message)s",
    datefmt="[%X]",
    handlers=[RichHandler()],
)
logging.getLogger("telethon.client.downloads").addFilter(LogFilter())
logging.getLogger("telethon.network").addFilter(LogFilter())
logger = logging.getLogger("media_downloader")

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
FAILED_IDS: list = []
DOWNLOADED_IDS: list = []


def update_config(config: dict):
    """
    Update existing configuration file.

    Parameters
    ----------
    config: dict
        Configuration to be written into config file.
    """
    config["ids_to_retry"] = (
        list(set(config["ids_to_retry"]) - set(DOWNLOADED_IDS)) + FAILED_IDS
    )
    with open("config.yaml", "w") as yaml_file:
        yaml.dump(config, yaml_file, default_flow_style=False)
    logger.info("Updated last read message_id to config file")


def _can_download(_type: str, file_formats: dict, file_format: Optional[str]) -> bool:
    """
    Check if the given file format can be downloaded.

    Parameters
    ----------
    _type: str
        Type of media object.
    file_formats: dict
        Dictionary containing the list of file_formats
        to be downloaded for `audio`, `document` & `video`
        media types
    file_format: str
        Format of the current file to be downloaded.

    Returns
    -------
    bool
        True if the file format can be downloaded else False.
    """
    if _type in ["audio", "document", "video"]:
        allowed_formats: list = file_formats[_type]
        if not file_format in allowed_formats and allowed_formats[0] != "all":
            return False
    return True


def _is_exist(file_path: str) -> bool:
    """
    Check if a file exists and it is not a directory.

    Parameters
    ----------
    file_path: str
        Absolute path of the file to be checked.

    Returns
    -------
    bool
        True if the file exists else False.
    """
    return not os.path.isdir(file_path) and os.path.exists(file_path)


def _progress_callback(current: int, total: int, pbar: tqdm) -> None:
    """
    Update progress bar for file downloads.

    Parameters
    ----------
    current: int
        Current number of bytes downloaded.
    total: int
        Total number of bytes to download.
    pbar: tqdm
        Progress bar instance to update.
    """
    if pbar.total != total:
        pbar.total = total
        pbar.reset()
    pbar.update(current - pbar.n)


async def _get_media_meta(
    media_obj: Union[Document, Photo],
    _type: str,
    download_directory: Optional[str] = None,
) -> Tuple[str, Optional[str]]:
    """Extract file name and file id from media object.

    Parameters
    ----------
    media_obj: Union[Document, Photo]
        Media object to be extracted.
    _type: str
        Type of media object.
    download_directory: Optional[str]
        Custom directory path for downloads. If None, uses default structure.

    Returns
    -------
    Tuple[str, Optional[str]]
        file_name, file_format
    """
    file_format: Optional[str] = None
    if hasattr(media_obj, "mime_type") and media_obj.mime_type:
        file_format = media_obj.mime_type.split("/")[-1]
    elif _type == "photo":
        file_format = "jpg"
    elif _type == "text":
        file_format = "txt"

    # Determine base directory for downloads
    base_dir = download_directory if download_directory else THIS_DIR

    if _type in ["voice", "video_note"]:
        file_name: str = os.path.join(
            base_dir,
            _type,
            f"{_type}_{media_obj.date.isoformat()}.{file_format}",
        )
    else:
        file_name_base = ""
        if hasattr(media_obj, "attributes"):
            for attr in media_obj.attributes:
                if hasattr(attr, "file_name"):
                    file_name_base = attr.file_name
                    break
        if file_name_base == "":
            if hasattr(media_obj, "id"):
                file_name_base = f"{_type}_{media_obj.id}"
        file_name = os.path.join(base_dir, _type, file_name_base)
    return file_name, file_format


def get_media_type(message: Message) -> Optional[str]:
    """
    Determine the media type from the message's media attributes.

    Parameters
    ----------
    message: Message
        The Telethon message object.

    Returns
    -------
    Optional[str]
        The media type ('photo', 'video', 'audio', 'voice', 'video_note', 'document')
        or None.
    """
    if not message.media or isinstance(message.media, MessageMediaWebPage):
        if not getattr(message, "text", ""):
            return None
        else:
            return "text"
    if isinstance(message.media, MessageMediaPhoto):
        return "photo"
    if isinstance(message.media, MessageMediaDocument):
        doc = message.media.document
        for attr in doc.attributes:
            if hasattr(attr, "voice") and isinstance(attr.voice, bool):
                return "voice" if attr.voice else "audio"
            if hasattr(attr, "round_message") and isinstance(attr.round_message, bool):
                return "video_note" if attr.round_message else "video"
        return "document"
    return None

# Кэш для заголовков топиков: ключ — (chat_id, starter_msg_id) -> title
TOPIC_TITLE_CACHE = {}

async def download_media(  # pylint: disable=too-many-locals
    client: TelegramClient,
    message: Message,
    media_types: List[str],
    file_formats: dict,
    sender_ids_to_include: List[str],
    download_directory: Optional[str] = None,
):
    """
    Download media from Telegram.

    Each of the files to download are retried 3 times with a
    delay of 5 seconds each.

    Parameters
    ----------
    client: TelegramClient
        Client to interact with Telegram APIs.
    message: Message
        Message object retrieved from telegram.
    media_types: list
        List of strings of media types to be downloaded.
        Ex : ["audio", "photo"]
        Supported formats:
            * audio
            * document
            * photo
            * video
            * video_note
            * voice
    file_formats: dict
        Dictionary containing the list of file_formats
        to be downloaded for `audio`, `document` & `video`
        media types.
    sender_ids_to_include: list
    download_directory: Optional[str]
        Custom directory path for downloads. If None, uses default structure.

    Returns
    -------
    int
        Current message id.
    """
    def _sanitize_name(name: str) -> str:
        """Make filename safe: remove path separators and unwanted chars."""
        import re

        # remove surrounding quotes/spaces
        name = name.strip().strip('\'"')
        # replace path separators
        name = name.replace(os.path.sep, "_")
        if os.path.altsep:
            name = name.replace(os.path.altsep, "_")
        # keep safe chars: letters, numbers, space, dash, underscore, dot
        # name = re.sub(r"[^A-Za-z0-9\u00C0-\u017Fa-z0-9 \-_\.]", "_", name)
        name = re.sub(r'[<>\\/|:*?"]', '_', name)
        # collapse multiple spaces/underscores
        name = re.sub(r"[ \t]+", " ", name)
        name = re.sub(r"_+", "_", name)
        # trim and limit length
        name = name.strip(" _.-")
        if len(name) > 200:
            name = name[:200]
        # fallback
        return name or "file"

    for retry in range(3):
        try:
            if str(message.sender_id) not in sender_ids_to_include:
                return message.id

            _type = get_media_type(message)
            logger.debug("Processing message %s of type %s", message.id, _type)
            if not _type or _type not in media_types:
                return message.id
            media_obj = message.photo if _type == "photo" else message.document
            file_name, file_format = await _get_media_meta(
                media_obj, _type, download_directory
            )

            # --- определяем suggested_basename (первая непустая строка в message.text) ---
            suggested_basename = None
            if getattr(message, "text", None):
                for ln in message.text.splitlines():
                    ln = ln.strip()
                    if ln:
                        end = 15
                        if len(ln) < end:
                            end = len(ln)-1
                        suggested_basename = ln[:end]
                        break
            # --- end suggested basename ---

            # --- check for forum topic reply and get topic title (cached) ---
            topic_dir = None
            try:
                reply_header = getattr(message, "reply_to", None)
                # try both locations for reply_to_msg_id (depends on TL)
                starter_msg_id = None
                if reply_header:
                    starter_msg_id = getattr(reply_header, "reply_to_top_id", None)
                # fallback: maybe message has top-level reply_to_msg_id
                if starter_msg_id is None:
                    starter_msg_id = getattr(message, "reply_to_msg_id", None)

                forum_flag = False
                if reply_header:
                    forum_flag = bool(getattr(reply_header, "forum_topic", False))
                # Some TL versions might store flag differently; also check attribute on message
                if not forum_flag:
                    forum_flag = bool(getattr(message, "is_topic_message", False))

                if forum_flag and starter_msg_id:
                    chat_id = getattr(message.chat, "id", None) or getattr(message, "chat_id", None) or getattr(message, "peer_id", None)
                    cache_key = (chat_id, starter_msg_id)
                    title = TOPIC_TITLE_CACHE.get(cache_key)
                    if not title:
                        # fetch starter message (MessageService) — может вернуть Message или список
                        starter = await client.get_messages(message.chat.id, ids=starter_msg_id)
                        starter_msg = None
                        if starter:
                            # client.get_messages может вернуть Message или list
                            if isinstance(starter, (list, tuple)):
                                starter_msg = starter[0]
                            else:
                                starter_msg = starter
                        if starter_msg:
                            action = getattr(starter_msg, "action", None)
                            title = getattr(action, "title", None) if action is not None else None
                            if title:
                                TOPIC_TITLE_CACHE[cache_key] = title
                    if title:
                        safe_title = _sanitize_name(title)
                        if safe_title:
                            topic_dir = safe_title
                            logger.debug("Topic title for chat %s starter %s = %s", chat_id, starter_msg_id, safe_title)
            except Exception:
                logger.exception("Failed to resolve forum topic title for message %s", message.id)
            # --- end forum topic handling ---

            # --- replace original media name with first line from message.text (if present) ---
            if suggested_basename:
                safe_base = _sanitize_name(suggested_basename)
                suffixes = "".join(pathlib.Path(file_name).suffixes)
                parent = os.path.dirname(file_name)
                # prepend topic_dir if present
                if topic_dir:
                    parent = os.path.join(parent, topic_dir)
                file_name = os.path.join(parent, safe_base + suffixes)
                logger.debug("Using suggested name from message.text (with topic): %s", file_name)
            else:
                # if no suggested basename but topic_dir present — insert topic subfolder keeping original filename
                if topic_dir:
                    parent = os.path.dirname(file_name)
                    base = os.path.basename(file_name)
                    parent = os.path.join(parent, topic_dir)
                    file_name = os.path.join(parent, base)
                    logger.debug("Using topic dir for original filename: %s", file_name)
            # --- end replace ---

            if _can_download(_type, file_formats, file_format):
                try:
                    # write the whole message.text to file_name + ".txt"
                    text_path = f"{file_name}.txt"
                    text_content = getattr(message, "text", "") or ""
                    logger.debug("Writing message.text to %s", text_path)

                    def _write_file(path: str, content: str) -> None:
                        # Ensure parent dir exists (if file_name contained dirs)
                        parent_dir = os.path.dirname(path)
                        if parent_dir and not os.path.exists(parent_dir):
                            os.makedirs(parent_dir, exist_ok=True)
                        with open(path, "w", encoding="utf-8") as fh:
                            fh.write(content)

                    # Run blocking file I/O in thread pool so we don't block the event loop
                    await asyncio.to_thread(_write_file, text_path, text_content)
                    logger.info("Text saved to %s", text_path)
                except Exception:
                    logger.exception("Failed to write text file for message %s", message.id)
                if not media_obj:
                    return message.id
                # Create progress bar for download
                file_size = getattr(media_obj, "size", 0)
                # Use original file name if available, otherwise generated name
                display_name = getattr(
                    media_obj, "file_name", os.path.basename(file_name)
                )
                desc = f"Downloading {display_name}"
                logger.info(desc)

                if _is_exist(file_name):
                    file_name = get_next_name(file_name)
                    with tqdm(
                        total=file_size, unit="B", unit_scale=True, desc=desc
                    ) as pbar:
                        # pylint: disable=cell-var-from-loop
                        download_path = await client.download_media(
                            message,
                            file=file_name,
                            progress_callback=lambda c, t: _progress_callback(
                                c, t, pbar
                            ),
                        )
                        download_path = manage_duplicate_file(
                            download_path
                        )  # type: ignore
                else:
                    with tqdm(
                        total=file_size, unit="B", unit_scale=True, desc=desc
                    ) as pbar:
                        # pylint: disable=cell-var-from-loop
                        download_path = await client.download_media(
                            message,
                            file=file_name,
                            progress_callback=lambda c, t: _progress_callback(
                                c, t, pbar
                            ),
                        )
                if download_path:
                    logger.info("Media downloaded - %s", download_path)
                    logger.debug("Successfully downloaded message %s", message.id)
                DOWNLOADED_IDS.append(message.id)
            break
        except FileReferenceExpiredError:
            logger.warning(
                "Message[%d]: file reference expired, refetching...", message.id
            )
            messages = await client.get_messages(message.chat.id, ids=message.id)
            message = messages[0] if messages else message
            if retry == 2:
                logger.error(
                    "Message[%d]: file reference expired, skipping download.",
                    message.id,
                )
                FAILED_IDS.append(message.id)
        except TimeoutError:
            logger.warning(
                "Timeout Error occurred when downloading Message[%d], "
                "retrying after 5 seconds",
                message.id,
            )
            await asyncio.sleep(5)
            if retry == 2:
                logger.error(
                    "Message[%d]: Timing out after 3 retries, download skipped.",
                    message.id,
                )
                FAILED_IDS.append(message.id)
        except Exception as e:
            logger.error(
                "Message[%d]: could not be downloaded due to following "
                "exception:\n[%s].",
                message.id,
                e,
                exc_info=True,
            )
            FAILED_IDS.append(message.id)
            break
    return message.id


async def process_messages(
    client: TelegramClient,
    messages: List[Message],
    media_types: List[str],
    file_formats: dict,
    sender_ids_to_include: List[str],
    download_directory: Optional[str] = None,
) -> int:
    """
    Download media from Telegram.

    Parameters
    ----------
    client: TelegramClient
        Client to interact with Telegram APIs.
    messages: list
        List of telegram messages.
    media_types: list
        List of strings of media types to be downloaded.
        Ex : `["audio", "photo"]`
        Supported formats:
            * audio
            * document
            * photo
            * video
            * video_note
            * voice
    file_formats: dict
        Dictionary containing the list of file_formats
        to be downloaded for `audio`, `document` & `video`
        media types.
    sender_ids_to_include: list
    download_directory: Optional[str]
        Custom directory path for downloads. If None, uses default structure.

    Returns
    -------
    int
        Max value of list of message ids.
    """
    message_ids = await asyncio.gather(
        *[
            download_media(
                client, message, media_types, file_formats, sender_ids_to_include, download_directory
            )
            for message in messages
        ]
    )
    logger.info("Processed batch of %d messages", len(messages))
    last_message_id: int = max(message_ids)
    return last_message_id


async def begin_import(  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
    config: dict, pagination_limit: int
) -> dict:
    """
    Create telethon client and initiate download.

    The telethon client is created using the ``api_id``, ``api_hash``
    from the config and iter through message offset on the
    ``last_message_id`` and the requested file_formats.

    Parameters
    ----------
    config: dict
        Dict containing the config to create telethon client.
    pagination_limit: int
        Number of message to download asynchronously as a batch.

    Returns
    -------
    dict
        Updated configuration to be written into config file.
    """
    proxy = config.get("proxy")
    proxy_dict = None
    if proxy:
        proxy_dict = {
            "proxy_type": proxy["scheme"],
            "addr": proxy["hostname"],
            "port": proxy["port"],
            "username": proxy.get("username"),
            "password": proxy.get("password"),
        }
    client = TelegramClient(
        "media_downloader",
        api_id=config["api_id"],
        api_hash=config["api_hash"],
        proxy=proxy_dict,
        device_model=DEVICE_MODEL,
        system_version=SYSTEM_VERSION,
        app_version=APP_VERSION,
        lang_code=LANG_CODE,
    )
    await client.start()
    last_read_message_id: int = config["last_read_message_id"]
    start_date_val = config.get("start_date")
    if isinstance(start_date_val, str) and start_date_val.strip():
        start_date = datetime.fromisoformat(start_date_val)
        if start_date.tzinfo is None:
            start_date = start_date.replace(tzinfo=timezone.utc)
    elif isinstance(start_date_val, date):
        start_date = datetime.combine(
            start_date_val, datetime.min.time(), tzinfo=timezone.utc
        )
    else:
        start_date = None
    logger.info("Start date filter: %s", start_date or "None")
    end_date_val = config.get("end_date")
    if isinstance(end_date_val, str) and end_date_val.strip():
        end_date = datetime.fromisoformat(end_date_val)
        if end_date.tzinfo is None:
            end_date = end_date.replace(tzinfo=timezone.utc)
    elif isinstance(end_date_val, date):
        end_date = datetime.combine(
            end_date_val, datetime.min.time(), tzinfo=timezone.utc
        )
    else:
        end_date = None
    logger.info("End date filter: %s", end_date or "None")
    max_messages_val = config.get("max_messages")
    if isinstance(max_messages_val, int):
        max_messages = max_messages_val
    elif isinstance(max_messages_val, str) and max_messages_val.strip():
        max_messages = int(max_messages_val)
    else:
        max_messages = None
    logger.info("Max messages to download: %s", max_messages or "Unlimited")
    download_directory_val = config.get("download_directory")
    if isinstance(download_directory_val, str) and download_directory_val.strip():
        download_directory = download_directory_val.strip()
        # Convert to absolute path if relative
        if not os.path.isabs(download_directory):
            download_directory = os.path.abspath(download_directory)
        # Create directory if it doesn't exist
        os.makedirs(download_directory, exist_ok=True)
        logger.info("Custom download directory: %s", download_directory)
    else:
        download_directory = None
        logger.info("Download directory: Default")
    topic_id = config.get("topic_id")
    if isinstance(topic_id, int) and topic_id:
        logger.info("Topic filter: %d", topic_id)
    else:
        topic_id = None
    iter_kwargs: dict = {
        "min_id": last_read_message_id + 1,
        "reverse": True,
    }
    if topic_id:
        iter_kwargs["reply_to"] = topic_id
    messages_iter = client.iter_messages(config["chat_id"], **iter_kwargs)
    messages_list: list = []
    pagination_count: int = 0
    if config["ids_to_retry"]:
        logger.info("Downloading files failed during last run...")
        skipped_messages: list = await client.get_messages(  # type: ignore
            config["chat_id"], ids=config["ids_to_retry"]
        )
        for message in skipped_messages:
            pagination_count += 1
            messages_list.append(message)

    async for message in messages_iter:  # type: ignore
        if end_date and message.date > end_date:
            continue
        if start_date and message.date < start_date:
            break
        if pagination_count != pagination_limit:
            pagination_count += 1
            messages_list.append(message)
        else:
            last_read_message_id = await process_messages(
                client,
                messages_list,
                config["media_types"],
                config["file_formats"],
                config["sender_ids_to_include"],
                download_directory,
            )
            if max_messages and len(DOWNLOADED_IDS) >= max_messages:
                break
            pagination_count = 0
            messages_list = []
            messages_list.append(message)
            config["last_read_message_id"] = last_read_message_id
            update_config(config)
    if messages_list:
        last_read_message_id = await process_messages(
            client,
            messages_list,
            config["media_types"],
            config["file_formats"],
            config["sender_ids_to_include"],
            download_directory,
        )

    await client.disconnect()
    config["last_read_message_id"] = last_read_message_id
    return config


def main():
    """Main function of the downloader."""
    with open(os.path.join(THIS_DIR, "config.yaml")) as f:
        config = yaml.safe_load(f)
    updated_config = asyncio.get_event_loop().run_until_complete(
        begin_import(config, pagination_limit=1)
    )
    if FAILED_IDS:
        logger.info(
            "Downloading of %d files failed. "
            "Failed message ids are added to config file.\n"
            "These files will be downloaded on the next run.",
            len(set(FAILED_IDS)),
        )
    update_config(updated_config)
    check_for_updates()


if __name__ == "__main__":
    print_meta(logger)
    main()
