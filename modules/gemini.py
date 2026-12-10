"""
Gemini AI integration module.
"""

import logging
import os
import mimetypes
import asyncio
from datetime import datetime, timedelta, timezone

from google import genai
from google.genai import errors as genai_errors

from modules import state
from modules.exceptions import (
    GeminiApiInitializeException,
    GeminiFilesListingException,
    GeminiQueryException,
    GeminiRagUploadException,
)
from modules.repos import clone_or_pull_repo, list_files_in_folder
from modules.prompt_security import build_safe_prompt, validate_prompt_safety

mimetypes.add_type("text/markdown", ".md")


def gemini_discover_models() -> list[str]:
    """
    Query the API for the models available to this key and log those supporting text generation.
    Informational only: it does not change MODELS_LIST. Never raises.
    """
    if state.GEMINI_CLIENT is None:
        return []

    try:
        all_models = list(state.GEMINI_CLIENT.models.list())
    except Exception as e:
        logging.warning("Model discovery failed: %s", e)
        return []

    text_models = [m for m in all_models if "generateContent" in (m.supported_actions or [])]
    logging.info("Model discovery: API returned [%i] models, [%i] support generateContent", len(all_models), len(text_models))

    names: list[str] = []
    for model in text_models:
        name = str(model.name or "").removeprefix("models/")
        names.append(name)
        logging.info("Discovered model [%s] (display: [%s], input tokens: [%s], output tokens: [%s])",
                     name, model.display_name, model.input_token_limit, model.output_token_limit)

    configured = {m.name for m in state.MODELS_LIST}
    for name in sorted(configured - set(names)):
        logging.warning("Configured model [%s] was not returned by the API with generateContent support", name)

    return names


def gemini_initialize(update_repository: bool = True) -> None:
    """Initializes the Gemini AI parameters"""

    try:
        # Configure Gemini API
        logging.info("Configuring Gemini API from environment")
        state.GEMINI_CLIENT = genai.Client(api_key=state.GOOGLE_API_KEY)
        # Initialize the Gemini model
        logging.info("Initializing Gemini client for model [%s]", state.GOOGLE_API_MODEL)
        if not state.MODELS_DISCOVERED:
            state.MODELS_DISCOVERED = True
            gemini_discover_models()
    except Exception as e:
        logging.critical("Failed to initialize Gemini client: %s", e)
        raise GeminiApiInitializeException(e) from e

    try:
        # Get the list of uploaded files to the cloud
        logging.debug("Retrieving the list of files that are currently on the cloud")
        existing_files_on_cloud = state.GEMINI_CLIENT.files.list()

        # Delete existing files
        for file_to_delete in existing_files_on_cloud:
            logging.debug("Deleting old file [%s] uploaded on [%s] with hash [%s]", file_to_delete.name, file_to_delete.create_time, file_to_delete.sha256_hash)
            state.GEMINI_CLIENT.files.delete(name=str(file_to_delete.name))
            logging.debug("File [%s] was deleted", file_to_delete.name)
    except Exception as e:
        logging.error("Failed to delete existing files on the cloud: %s", e)

    if update_repository:
        # Clone or pull the repository when called outside the scheduled refresh flow.
        clone_or_pull_repo()

    # List of file paths to upload as source
    try:
        logging.debug("Fetching all files in the cloned repository")
        source_file_paths = list_files_in_folder(state.LOCAL_REPO_PATH)
        logging.info("Found %i files in cloned repository", len(source_file_paths))
    except Exception as e:
        logging.critical("Cannot retrieve documents from cloned repository, error: %s", e)
        raise GeminiFilesListingException(e) from e

    # Make sure list is empty in case of new uploads
    state.UploadedFiles.clear()
    state.GEMINI_FILES_EXPIRE_AT = None

    # Upload each file and store the uploaded file references
    for source_file in source_file_paths:
        try:
            logging.debug("Uploading source file: [%s]", source_file)
            mime_type = mimetypes.guess_type(source_file)[0] or "text/markdown"
            uploaded_file = state.GEMINI_CLIENT.files.upload(
                file=source_file,
                config={
                    "display_name": os.path.basename(source_file),
                    "mime_type": mime_type,
                },
            )
            state.UploadedFiles.append(uploaded_file)
            expiration_time = _as_utc(getattr(uploaded_file, "expiration_time", None))
            if expiration_time is not None and (
                state.GEMINI_FILES_EXPIRE_AT is None
                or expiration_time < state.GEMINI_FILES_EXPIRE_AT
            ):
                state.GEMINI_FILES_EXPIRE_AT = expiration_time
            logging.debug("Source file [%s] uploaded successfully. Expire date: [%s]", source_file, expiration_time)
        except Exception as e:
            logging.warning("Failed to upload file [%s]: %s", source_file, e)
    if len(state.UploadedFiles) > 0:
        logging.info("Uploaded %i files to Gemini AI", len(state.UploadedFiles))
    else:
        raise GeminiRagUploadException("No valid files could be uploaded to Gemini AI")


def _as_utc(value: datetime | str | None) -> datetime | None:
    """Convert a Gemini expiration value to an aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def gemini_files_need_refresh(now: datetime | None = None) -> bool:
    """Return whether uploaded files are absent or within the refresh margin."""
    if now is None:
        now = datetime.now(timezone.utc)
    now = _as_utc(now)
    if now is None:
        return True

    if not state.UploadedFiles or state.GEMINI_FILES_EXPIRE_AT is None:
        return True

    refresh_at = state.GEMINI_FILES_EXPIRE_AT - timedelta(seconds=state.GEMINI_FILE_REFRESH_MARGIN_SECONDS)
    return now >= refresh_at


async def gemini_query_sources(user_request: str, user_id: int | None = None) -> dict:
    """
    Queries the uploaded PDFs with the given prompt.
    Uses safe templating to prevent prompt injection attacks.
    
    Returns:
        dict with keys: 'response' (str), 'tokens' (int)
    """
    conversation_context = ""
    if user_id is not None:
        conversation_context = state.USER_CONTEXT.format_for_prompt(user_id)

    # Build safe prompt using Jinja2 templating (prevents prompt injection attacks)
    prompt = build_safe_prompt(state.TELEGRAM_BOT_NAME, user_request, conversation_context)
    
    # Validate prompt safety (defense in depth)
    if not validate_prompt_safety(prompt, user_request):
        logging.warning("Prompt safety validation failed, but proceeding with caution")
    
    logging.debug("Generated prompt with %i characters", len(prompt))

    try:
        if (state.GOOGLE_API_MODEL.lower() == "auto") or (state.GOOGLE_API_MODEL.strip() == ""):
            response_text, tokens = await gemini_generate_content_auto_model(prompt)
        else:
            response_text, tokens = await gemini_generate_content_fixed_model(prompt)

        logging.info("Successfully retrieved [%i] characters response from Gemini API (tokens: %i)", 
                    len(response_text), tokens)
        return {"response": response_text, "tokens": tokens}
    except Exception as e:
        logging.error("Failed to query Gemini API: %s", e)
        raise GeminiQueryException(e) from e


async def gemini_generate_content_fixed_model(user_request: str) -> tuple[str, int]:
    """Generates content using a fixed Gemini model. Returns (response, token_count)."""

    try:
        logging.debug("Using fixed Gemini model [%s] for the request", state.GOOGLE_API_MODEL)
        response, token_count = await _gemini_generate_content(user_request, state.GOOGLE_API_MODEL)
        logging.info("Gemini API call to [%s] used %i tokens", state.GOOGLE_API_MODEL, token_count)
    except Exception as e:
        logging.error("Failed to generate content with fixed model: %s", e)
        raise GeminiQueryException(e) from e

    return response, token_count


def _is_model_specific_error(error: Exception) -> bool:
    """Return True for API errors caused by the model (overloaded, missing, quota), not by the key or request."""
    return isinstance(error, genai_errors.APIError) and error.code in state.MODEL_FAILOVER_ERROR_CODES


async def gemini_generate_content_auto_model(user_request: str) -> tuple[str, int]:
    """
    Generates content trying each available model in order.
    A model failing with a model-specific error is blacklisted and the request moves to the next one.
    Returns (response, token_count).
    """

    if not state.MODELS_LIST:
        raise GeminiQueryException("No Gemini models are configured for automatic selection")

    tried_names: set[str] = set()
    last_error: Exception | None = None

    for model in state.MODELS_LIST:
        # The list may contain the same model name more than once
        if model.name in tried_names or not model.is_available():
            continue
        tried_names.add(model.name)

        logging.debug("Selected Gemini model [%s] for the request", model.name)
        request_timestamp = datetime.now(tz=timezone.utc)
        token_count = 0

        try:
            response, token_count = await _gemini_generate_content(user_request, model.name)
            logging.info("Gemini API call to [%s] used %i tokens", model.name, token_count)
            return response, token_count
        except Exception as e:
            if not _is_model_specific_error(e):
                logging.error("Failed to get response from Gemini API: %s", e)
                raise GeminiQueryException(e) from e
            last_error = e
            model.blacklist()
            logging.warning("Model [%s] failed with a model-specific error (%s), blacklisted until [%s]. Trying next model",
                            model.name, e, model.blacklisted_until)
        finally:
            # Log the request for rate limiting
            model.add_request(timestamp=request_timestamp, token_count=token_count)
            logging.info("Model [%s] request log updated. RPM: [%i], TPM: [%i], RPD: [%i]",
                         model.name, model.get_rpm(), model.get_tpm(), model.get_rpd())

    if last_error is not None:
        raise GeminiQueryException(f"All available Gemini models failed, last error: {last_error}") from last_error

    logging.warning("No Gemini model is currently available (rate limited or blacklisted)")
    raise GeminiQueryException("Service is currently unavailable due to high demand. Please try again later.")


async def _gemini_generate_content(user_request: str, model: str) -> tuple[str, int]:
    """Generates content using Gemini AI and returns the response along with token count."""

    await asyncio.to_thread(state.GEMINI_OPERATION_LOCK.acquire)
    try:
        if state.GEMINI_CLIENT is None:
            raise GeminiApiInitializeException("Gemini client is not initialized")

        response = await state.GEMINI_CLIENT.aio.models.generate_content(
            model=model,
            contents=[*state.UploadedFiles, user_request],
            config=state.MODEL_CONFIG,
        )
    finally:
        state.GEMINI_OPERATION_LOCK.release()

    # Get the number of tokens used
    token_count = 0
    if response.usage_metadata and response.usage_metadata.total_token_count:
        token_count = response.usage_metadata.total_token_count
        logging.debug("Gemini API used %i tokens", token_count)

    if not response or not response.text or len(response.text.strip()) <= 1:
        raise GeminiQueryException("Received empty response from Gemini API")

    return response.text.strip(), token_count
