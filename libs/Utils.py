import os
import re
import time
import uuid
import wave
from html import unescape
from io import BytesIO
from xml.sax.saxutils import escape, quoteattr

import pandas as pd
import requests
from PIL import Image
import azure.cognitiveservices.speech as speechsdk
from azure.storage.blob import BlobServiceClient, ContentSettings
from libs.Logger import logger
from pydub import AudioSegment
from dotenv import load_dotenv

load_dotenv()

# Voice mappings
voices = {
    "nanami": "ja-JP-NanamiNeural",
    "masaru": "ja-JP-KeitaNeural",
    "daichi": "ja-JP-DaichiNeural",
    "mayu": "ja-JP-ShioriNeural"
}

# Initialize Blob client
blob_service_client = BlobServiceClient.from_connection_string(os.getenv("AZURE_STORAGE_CONNECTION_STRING"))
container_client = blob_service_client.get_container_client(os.getenv("AZURE_VOICE_CONTAINER", "voice"))

def collect_vocabulary(file_path):
    # Read the CSV file
    data = pd.read_csv(file_path)
    # Shuffle the rows and reset the index
    words = data.iloc[:, :2].sample(frac=1).reset_index(drop=True)
    # Extract the second column (values) and convert to a single-line string
    vocab_string = ','.join(words.iloc[:, 1].astype(str).tolist())
    return vocab_string



def _load_vocab_and_resources(level: str):
    project_path = os.getenv("PROJECT_PATH")

    # vocab
    vocab_file = os.path.join(project_path, f"vocab/{level}.csv")
    vocab = collect_vocabulary(vocab_file)

    # topics
    topics_file = os.path.join(project_path, "vocab", "topics.txt")
    with open(topics_file, "r", encoding="utf-8") as file:
        topics_list = [line.strip() for line in file]

    # grammar
    grammar_file = os.path.join(project_path, "vocab", f"{level}_sentence_grammar.txt")
    with open(grammar_file, "r", encoding="utf-8") as file:
        grammar_list = [line.strip() for line in file]

    return vocab, topics_list, grammar_list

def render_to_html(sections):
    html = """
    <!DOCTYPE html>
        <html lang="ja">
        <head>
            <meta charset="UTF-8">
            <meta http-equiv="Content-Language" content="ja">
            <title>日本語ページ</title>
        </head>
        <body style="text-align: left;">\n
    """
    for section in sections:
        html += f'<h1>{section.get("section_title", "")}</h1>\n'
        for subsection in section.get("subsections", []):
            html += f'<h2>{subsection.get("subsection_title", "")}</h2>\n'
            if "description" in subsection:
                html += f'<p>{subsection["description"]}</p>\n'
            for idx, qtopic in enumerate(subsection.get("question_topics", []), 1):
                result = qtopic.get("result", {})
                if isinstance(result, dict):
                    html += _render_result(
                        result, idx, subsection_title=subsection.get("subsection_title")
                    )
    html += '</body></html>'
    return html

def _render_result(result, idx=1, subsection_title=None):
    html = f'<strong>{idx}番.</strong></br></br>'
    if isinstance(result, dict):
        if "html_article" in result:
            html += result["html_article"] + "\n"
        if "html_question" in result:
            html += f'<p>{result["html_question"]}</p>'
        if "background" in result:
            html += f'<p><strong>Background: </strong>{result["background"]}</p>\n'
        if "conversation" in result and isinstance(result["conversation"], list):
            html += '<div style="margin: 1em 0; padding: 1em; border: 1px solid #ccc;">\n'
            for turn in result["conversation"]:
                gender = turn.get("gender", "unknown")
                context = turn.get("context", "")
                html += f'<p><strong>{gender.capitalize()}:</strong> {context}</p>\n'
            html += '</div>\n'
        if "follow_up" in result:
            html += f'<p><strong>follow-up question: </strong>{result["follow_up"]}</p>\n'
        if "audio" in result:
            html += f'<audio controls style="margin-left:1em;">\n'
            html += f'  <source src="{result["audio"]}" type="audio/mpeg">\n'
            html += 'Your browser does not support the audio element.\n'
            html += '</audio>\n'
        if "image" in result:
            html += f'<div style="margin:1em 0;">\n'
            html += f'  <img src="{result["image"]}" alt="Result image" style="max-width:30%; border:1px solid #ccc; border-radius:8px;">\n'
            html += '</div>\n'
        if "choices" in result:
            correct = result.get("correct_answer", -1)
            html += '<ul>\n'
            for idx, choice in enumerate(result["choices"], 1):
                if idx == correct:
                    html += f"<li>{idx}. <b>{choice}</b> <span style='color:green;'>(correct)</span></li>\n"
                else:
                    html += f"<li>{idx}. {choice}</li>\n"
            html += '</ul>\n'
        if "questions" in result and isinstance(result["questions"], list):
            for idx, q in enumerate(result["questions"],1):
                html += f'<p><strong>{idx}.{q["html_question"]}</strong></p>\n'
                if "choices" in q:
                    correct = q.get("correct_answer", -1)
                    html += '<ul>\n'
                    for idx, choice in enumerate(q["choices"], 1):
                        number = f"{idx}. " if subsection_title == "info_retrieval" else ""
                        if idx == correct:
                            html += f"<li>{number}<b>{choice}</b> <span style='color:green;'>(correct)</span></li>\n"
                        else:
                            html += f"<li>{number}{choice}</li>\n"
                    html += '</ul>\n'
        if "listen_questions" in result and isinstance(result["listen_questions"], list):
            for idx, q in enumerate(result["listen_questions"],1):
                html += f'<p><strong>{idx}.{q["follow_up"]}</strong></p>\n'
                if "choices" in q:
                    correct = q.get("correct_answer", -1)
                    html += '<ul>\n'
                    for idx, choice in enumerate(q["choices"], 1):
                        if idx == correct:
                            html += f"<li><b>{choice}</b> <span style='color:green;'>(correct)</span></li>\n"
                        else:
                            html += f"<li>{choice}</li>\n"
                    html += '</ul>\n'
        return html


def AzureAIVoice(text, voice_name, filename, speed="0%"):
    """Synthesize plain text into a validated WAV file, reporting Azure failures."""
    if not isinstance(text, str):
        raise ValueError(f"Speech text must be a string for {filename}")

    # Generated conversations may contain HTML breaks and speaker labels; neither
    # should be inserted verbatim as SSML or read aloud as part of the dialogue.
    text = re.sub(r"<\s*br\s*/?\s*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</?(?:p|div)\b[^>]*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</?[A-Za-z][^>]*>", "", text)
    text = unescape(text)
    text = re.sub(r"^(?:男|女)(?:[12１２])?\s*[：:]\s*", "", text.strip())
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        raise ValueError(f"Speech text is empty after removing markup for {filename}")

    # Use a unique temporary file, then atomically replace only after validation.
    # A failed request cannot leave an empty WAV or overwrite a previous result.
    temp_filename = f"{filename}.{uuid.uuid4().hex}.tmp.wav"
    synthesizer = None
    result = None
    try:
        ssml = (
            '<speak xmlns="http://www.w3.org/2001/10/synthesis" version="1.0" xml:lang="ja-JP">'
            f'<voice name={quoteattr(voice_name)}><prosody rate={quoteattr(speed)} pitch="medium">'
            f'{escape(text)}</prosody></voice></speak>'
        )
        for attempt in range(5):
            speech_config = speechsdk.SpeechConfig(subscription=os.environ["SPEECH_KEY"], endpoint=os.environ["SPEECH_ENDPOINT"])
            speech_config.speech_synthesis_voice_name = voice_name
            speech_config.set_speech_synthesis_output_format(
                speechsdk.SpeechSynthesisOutputFormat.Riff16Khz16BitMonoPcm
            )
            audio_config = speechsdk.audio.AudioOutputConfig(filename=temp_filename)
            synthesizer = speechsdk.SpeechSynthesizer(speech_config=speech_config, audio_config=audio_config)
            result = synthesizer.speak_ssml_async(ssml).get()
            if result.reason == speechsdk.ResultReason.SynthesizingAudioCompleted:
                break
            details = result.cancellation_details if result.reason == speechsdk.ResultReason.Canceled else None
            reason = getattr(details, "reason", None)
            code = getattr(details, "error_code", None)
            error = getattr(details, "error_details", None)
            failure = (
                f"Azure speech synthesis failed for {filename}: "
                f"result={result.reason}, cancellation={reason}, code={code}, details={error}"
            )
            # Drop the synthesizer on every path: its native output stream keeps
            # the temp file open, which on Windows blocks retry, os.replace and
            # cleanup with WinError 32 for as long as the object stays alive.
            synthesizer = None
            result = None
            transient = code in (
                speechsdk.CancellationErrorCode.ServiceTimeout,
                speechsdk.CancellationErrorCode.ConnectionFailure,
            )
            if transient and attempt < 4:
                logger.warning(f"{failure} — retrying ({attempt + 1}/4)")
                # Exponential backoff gives a slow/stalled speech endpoint time to
                # recover between attempts (ServiceTimeout is server-side RTF).
                time.sleep(min(2 ** (attempt + 1), 30))
                continue
            raise RuntimeError(failure)
        # Release the synthesizer before file operations even on success: the
        # stream can stay open briefly after get() returns.
        synthesizer = None
        result = None
        try:
            with wave.open(temp_filename, "rb") as audio:
                if audio.getnframes() <= 0:
                    raise ValueError("WAV contains no audio frames")
        except (OSError, EOFError, wave.Error, ValueError) as exc:
            raise RuntimeError(f"Azure returned an invalid WAV for {filename}: {exc}") from exc
        _replace_with_retry(temp_filename, filename)
    finally:
        synthesizer = None
        result = None
        if os.path.exists(temp_filename):
            try:
                _remove_with_retry(temp_filename)
            except PermissionError:
                # Never let cleanup mask the original error; the uniquely named
                # temp file is harmless and can be removed later.
                logger.warning(f"Temp speech file still locked, left on disk: {temp_filename}")


def _retry_file_op(operation, path, attempts=10, delay=0.3):
    """Retry a file operation while another process holds the Windows lock."""
    last_exc = None
    for attempt in range(attempts):
        try:
            operation(path)
            return
        except PermissionError as exc:
            last_exc = exc
            time.sleep(delay * (attempt + 1))
    raise last_exc


def _replace_with_retry(temp_filename, filename):
    _retry_file_op(lambda p: os.replace(temp_filename, p), filename)


def _remove_with_retry(path):
    _retry_file_op(os.remove, path)

def _generate_dialogue(content, type, seq, uid):

    base_path = os.environ["PROJECT_PATH"]

    # UID-specific subfolders
    voice_tmp = os.path.join(base_path, "tmp", uid)
    voice_source = os.path.join(base_path, "voice")
    voice_output = os.path.join(base_path, "output", uid)

    os.makedirs(voice_tmp, exist_ok=True)
    os.makedirs(voice_output, exist_ok=True)

    voice_map = {
        "male": "masaru",
        "female": "nanami",
    }

    dialogue = [
        (voice_map[line["gender"]], line["context"])
        for line in content["conversation"]
    ]

    output_files = []

    # Common sounds
    output_files.append(os.path.join(voice_source, "ding.wav"))

    # Sequence intro
    seq_file = os.path.join(voice_tmp, f"{type}_{seq}.wav")
    AzureAIVoice(f"{seq}番", voices["masaru"], seq_file, speed="0%")
    output_files.append(seq_file)
    output_files.append(os.path.join(voice_source, "empty_1s.wav"))

    # Background
    background_file = os.path.join(voice_tmp, f"{type}_{seq}_background.wav")
    AzureAIVoice(content["background"], voices["nanami"], background_file, speed="-5%")
    output_files.append(background_file)
    output_files.append(os.path.join(voice_source, "empty_1s.wav"))

    # Follow-up
    follow_up_file = os.path.join(voice_tmp, f"{type}_{seq}_follow_up.wav")
    AzureAIVoice(content["follow_up"], voices["nanami"], follow_up_file, speed="-5%")

    if type not in ["summary_understanding"]:
        output_files.append(follow_up_file)
        output_files.append(os.path.join(voice_source, "empty_1s.wav"))

    # Conversation
    for i, (speaker, text) in enumerate(dialogue):
        filename = os.path.join(voice_tmp, f"{type}_{seq}_{i}_speaker.wav")
        AzureAIVoice(text, voices[speaker], filename, speed="-5%")
        output_files.append(filename)

    output_files.append(os.path.join(voice_source, "ding.wav"))
    output_files.append(follow_up_file)

    # Generate Choice Voice
    if type in ["summary_understanding"]:
        for i, text in enumerate(content["choices"], start=1):
            option_seq = os.path.join(voice_tmp, f"{type}_{seq}_{i}_seq.wav")
            AzureAIVoice(f"{i}", voices["masaru"], option_seq, speed="-5%")

            option = os.path.join(voice_tmp, f"{type}_{seq}_{i}_option.wav")
            AzureAIVoice(text, voices["nanami"], option, speed="-5%")

            output_files.append(option_seq)
            output_files.append(option)

    # Combine audio
    combined = AudioSegment.empty()
    for file in output_files:
        logger.info(file)
        combined += AudioSegment.from_wav(file)

    # Final output
    filename = f"{type}_{seq}_conversation_output.mp3"
    target_file = os.path.join(voice_output, filename)

    combined.export(target_file, format="mp3", bitrate="96k")
    logger.info(f"Conversation audio saved as {target_file}")

    # Upload to blob with UID subfolder
    blob_name = f"{uid}/{filename}"
    try:
        with open(target_file, "rb") as data:
            container_client.upload_blob(
                name=blob_name,
                data=data,
                overwrite=True,
                timeout=300,
            )
        logger.info(f"✅ Uploaded {target_file} as blob {blob_name}")
    except Exception as e:
        logger.info(f"Upload failed: {e}")

    # Return full blob path
    return f"{os.environ['AZURE_CONTAINER_URL']}/{os.environ['AZURE_VOICE_CONTAINER']}/{blob_name}"


def _generate_multi_dialogue(content, type, seq, uid):
    base_path = os.environ["PROJECT_PATH"]

    # UID-specific subfolders
    voice_tmp = os.path.join(base_path, "tmp", uid)
    voice_source = os.path.join(base_path, "voice")
    voice_output = os.path.join(base_path, "output", uid)

    os.makedirs(voice_tmp, exist_ok=True)
    os.makedirs(voice_output, exist_ok=True)

    voice_map = {
        "male1": "masaru",
        "female1": "nanami",
        "male2": "daichi",
        "female2": "mayu",
    }

    dialogue = [
        (voice_map[line["gender"]], line["context"])
        for line in content["conversation"]
    ]

    output_files = []

    # Common sounds
    output_files.append(os.path.join(voice_source, "ding.wav"))

    # Sequence intro
    seq_file = os.path.join(voice_tmp, f"{type}_{seq}.wav")
    AzureAIVoice(f"{seq}番", voices["masaru"], seq_file, speed="0%")
    output_files.append(seq_file)
    output_files.append(os.path.join(voice_source, "empty_1s.wav"))

    # Background
    background_file = os.path.join(voice_tmp, f"{type}_{seq}_background.wav")
    AzureAIVoice(content["background"], voices["nanami"], background_file, speed="-5%")
    output_files.append(background_file)
    output_files.append(os.path.join(voice_source, "empty_1s.wav"))

    # Conversation
    for i, (speaker, text) in enumerate(dialogue):
        filename = os.path.join(voice_tmp, f"{type}_{seq}_{i}_speaker.wav")
        AzureAIVoice(text, voices[speaker], filename, speed="-5%")
        output_files.append(filename)

    # # Follow-up
    if type in ["comprehensive_expression_listen_answer"]:
        follow_up_file = os.path.join(voice_tmp, f"{type}_{seq}_follow_up.wav")
        AzureAIVoice(content["follow_up"], voices["nanami"], follow_up_file, speed="-5%")

        output_files.append(os.path.join(voice_source, "ding.wav"))
        output_files.append(follow_up_file)
    else:
        for i, text in enumerate(content["listen_questions"], start=1):
            output_files.append(os.path.join(voice_source, "ding.wav"))

            follow_up_file = os.path.join(voice_tmp, f"{type}_{seq}_{i}_follow_up.wav")
            AzureAIVoice(text['follow_up'], voices["nanami"], follow_up_file, speed="-5%")
            output_files.append(follow_up_file)

            output_files.append(os.path.join(voice_source, "empty_1s.wav"))


    # Generate Choice Voice
    if type in ["comprehensive_expression_listen_answer"]:
        for i, text in enumerate(content["choices"], start=1):
            option_seq = os.path.join(voice_tmp, f"{type}_{seq}_{i}_seq.wav")
            AzureAIVoice(f"{i}", voices["masaru"], option_seq, speed="-5%")

            option = os.path.join(voice_tmp, f"{type}_{seq}_{i}_option.wav")
            AzureAIVoice(text, voices["nanami"], option, speed="-5%")

            output_files.append(option_seq)
            output_files.append(option)

    # Combine audio
    combined = AudioSegment.empty()
    for file in output_files:
        logger.info(file)
        combined += AudioSegment.from_wav(file)

    # Final output
    filename = f"{type}_{seq}_conversation_output.mp3"
    target_file = os.path.join(voice_output, filename)

    combined.export(target_file, format="mp3", bitrate="96k")
    logger.info(f"Conversation audio saved as {target_file}")

    # Upload to blob with UID subfolder
    blob_name = f"{uid}/{filename}"
    try:
        with open(target_file, "rb") as data:
            container_client.upload_blob(
                name=blob_name,
                data=data,
                overwrite=True,
                timeout=300,
            )
        logger.info(f"✅ Uploaded {target_file} as blob {blob_name}")
    except Exception as e:
        logger.info(f"Upload failed: {e}")

    # Return full blob path
    return f"{os.environ['AZURE_CONTAINER_URL']}/{os.environ['AZURE_VOICE_CONTAINER']}/{blob_name}"


def _split_speaker(text):
    """Split a leading 男/女 speaker marker off an utterance (immediate_ack stem)."""
    match = re.match(r"^\s*(男|女)\s*[:：]\s*(.*)$", text, re.S)
    if match:
        gender = "male" if match.group(1) == "男" else "female"
        return gender, match.group(2).strip()
    return "female", text.strip()


def _generate_express(content, type, seq, uid):

    base_path = os.environ["PROJECT_PATH"]

    # UID-specific subfolders
    voice_tmp = os.path.join(base_path, "tmp", uid)
    voice_source = os.path.join(base_path, "voice")
    voice_output = os.path.join(base_path, "output", uid)

    os.makedirs(voice_tmp, exist_ok=True)
    os.makedirs(voice_output, exist_ok=True)

    voice_map = {
        "male": "masaru",
        "female": "nanami",
    }

    conversation = content.get("conversation") or []
    if conversation:
        dialogue = [(voice_map[line["gender"]], line["context"]) for line in conversation]
    else:
        # immediate_ack schema keeps the utterance in follow_up with a 男/女 prefix.
        gender, text = _split_speaker(content["follow_up"])
        dialogue = [(voice_map[gender], text)]

    output_files = []

    # Common sound
    output_files.append(os.path.join(voice_source, "ding.wav"))

    # Sequence intro
    seq_file = os.path.join(voice_tmp, f"{type}_{seq}.wav")
    AzureAIVoice(f"{seq}番", voices["masaru"], seq_file, speed="0%")
    output_files.append(seq_file)
    output_files.append(os.path.join(voice_source, "empty_1s.wav"))

    # Generate audio for the first dialogue line
    speaker, text = dialogue[0]
    filename = os.path.join(voice_tmp, f"{type}_{seq}_0_speaker.wav")
    AzureAIVoice(text, voices[speaker], filename, speed="-10%")
    output_files.append(filename)
    output_files.append(os.path.join(voice_source, "empty_1s.wav"))

    # Determine speakers for choices
    if speaker == "nanami":
        seq_speaker = "mayu"
        option_speaker = "masaru"
    else:
        seq_speaker = "masaru"
        option_speaker = "nanami"

    # Generate audio for the choices
    for i, text in enumerate(content["choices"], start=1):
        option_seq = os.path.join(voice_tmp, f"{type}_{seq}_{i}_seq.wav")
        AzureAIVoice(f"{i}", voices[seq_speaker], option_seq, speed="-10%")

        option = os.path.join(voice_tmp, f"{type}_{seq}_{i}_option.wav")
        AzureAIVoice(text, voices[option_speaker], option, speed="-10%")

        output_files.append(option_seq)
        output_files.append(option)

    # Merge audio files
    combined = AudioSegment.empty()
    for file in output_files:
        logger.info(file)
        combined += AudioSegment.from_wav(file)

    # Final output file (no UID prefix in filename)
    filename = f"{type}_{seq}_conversation_output.mp3"
    target_file = os.path.join(voice_output, filename)
    combined.export(target_file, format="mp3", bitrate="96k")
    logger.info(f"Conversation audio saved as {target_file}")

    # Upload to blob with UID subfolder
    blob_name = f"{uid}/{filename}"
    try:
        with open(target_file, "rb") as data:
            container_client.upload_blob(
                name=blob_name,
                data=data,
                overwrite=True,
                timeout=300,
                content_settings=ContentSettings(content_type="text/html")
            )
        logger.info(f"✅ Uploaded {target_file} as blob {blob_name}")
    except Exception as e:
        logger.info(f"Upload failed: {e}")

    # Return full blob path
    return f"{os.environ['AZURE_CONTAINER_URL']}/{os.environ['AZURE_VOICE_CONTAINER']}/{blob_name}"

# These public reference illustrations preserve the two existing JLPT image styles.
_EXPRESSION_REFERENCES = tuple(
    f"https://strolandaws8409947751408.blob.core.windows.net/$web/jlpt_refer0{i}.png"
    for i in range(1, 4)
)
_COMIC_REFERENCES = tuple(
    f"https://strolandaws8409947751408.blob.core.windows.net/$web/jlpt_refer0{i}.png"
    for i in range(4, 7)
)


def _generate_jlpt_image(prompt: str, reference_urls: tuple[str, ...]) -> str:
    """Generate an image synchronously and upload it to the existing image container."""
    # Import lazily so non-image tasks can run without initializing the image client.
    import google.genai as genai
    from google.genai import types as genai_types

    api_key = os.environ["GEMINI_API_KEY"]
    image_container = os.environ["AZURE_IMAGE_CONTAINER"]
    container_url = os.environ["AZURE_CONTAINER_URL"].rstrip("/")

    contents = [prompt]
    for url in reference_urls:
        response = requests.get(url, timeout=30)
        response.raise_for_status()
        with Image.open(BytesIO(response.content)) as reference:
            buffer = BytesIO()
            reference.save(buffer, format="PNG")
        contents.append(genai_types.Part(
            inline_data=genai_types.Blob(data=buffer.getvalue(), mime_type="image/png")
        ))

    client = genai.Client(api_key=api_key)
    try:
        response = client.models.generate_content(
            model="gemini-nano-banana-3",
            contents=contents,
            config=genai_types.GenerateContentConfig(
                response_modalities=["Image", "Text"],
                thinking_config=genai_types.ThinkingConfig(
                    thinking_level=genai_types.ThinkingLevel.HIGH,
                ),
                image_config=genai_types.ImageConfig(image_size="2K", aspect_ratio="3:2"),
            ),
        )
    finally:
        client.close()

    image_bytes = None
    for candidate in response.candidates or []:
        content = getattr(candidate, "content", None)
        for part in getattr(content, "parts", None) or []:
            inline_data = getattr(part, "inline_data", None)
            if inline_data and inline_data.data:
                image_bytes = inline_data.data
                break
        if image_bytes:
            break
    if not image_bytes:
        raise RuntimeError("Nano Banana returned no image data")

    # Keep the existing callback's 500px PNG output and public URL contract.
    with Image.open(BytesIO(image_bytes)) as image:
        image.load()
        # JLPT exam pictures are monochrome line art. The color image model can
        # still add colored accents (e.g. signage) despite a black-and-white
        # prompt, so force grayscale to guarantee the reference B&W style.
        image = image.convert("L")
        image.thumbnail((500, 500), Image.Resampling.LANCZOS)
        buffer = BytesIO()
        image.save(buffer, format="PNG")
    blob_name = f"jlpt_images/{uuid.uuid4().hex}.png"
    image_client = blob_service_client.get_container_client(image_container)
    image_client.upload_blob(
        name=blob_name,
        data=buffer.getvalue(),
        overwrite=False,
        timeout=300,
        content_settings=ContentSettings(content_type="image/png"),
    )
    logger.info("Uploaded generated image as blob %s", blob_name)
    return f"{container_url}/{image_container}/{blob_name}"


def _generate_image(prompt: str) -> str:
    return _generate_jlpt_image(
        "Draw a simple black-and-white line illustration in the style of JLPT exam pictures. "
        "Use minimal, clean outlines in pure grayscale (black ink on white with gray shading only), "
        "with no color anywhere. Do not include any text, words or signage. "
        "Use the attached illustrations as style references. Draw an arrow pointing to "
        "the person who speaks first. The image describes the following scene:\n\n" + prompt,
        _EXPRESSION_REFERENCES,
    )


def _generate_comic_strip(obj) -> str:
    choices = obj["choices"]
    if len(choices) != 4 or not all(isinstance(choice, str) and choice.strip() for choice in choices):
        raise ValueError("A comic strip requires four non-empty scene descriptions")
    scenes = "\n".join(f"{i}. {choice}" for i, choice in enumerate(choices, 1))
    # Ground the pictures in the actual listening content: pass the background,
    # the dialogue and the follow-up question so the panels share the real
    # characters, setting and situation instead of generic scenes.
    speaker_labels = {"male": "男", "male1": "男1", "male2": "男2",
                      "female": "女", "female1": "女1", "female2": "女2"}
    context_parts = []
    background = obj.get("background", "")
    if background:
        context_parts.append(background)
    for turn in obj.get("conversation", []):
        text = turn.get("context", "")
        if not text:
            continue
        speaker = speaker_labels.get(turn.get("gender", ""), turn.get("gender", ""))
        context_parts.append(f"{speaker}：{text}" if speaker else text)
    follow_up = obj.get("follow_up", "")
    if follow_up:
        context_parts.append(f"Follow-up question: {follow_up}")
    context = "\n".join(context_parts)
    return _generate_jlpt_image(
        "Create a four-panel black-and-white manga-style comic strip for a JLPT listening question. "
        "Use the conversation context below to establish the characters, their appearance, the setting "
        "and the situation, and draw all four panels in that same context with the same characters. "
        "The four panels are the four answer options: each shows a different candidate scene, so keep "
        "them visually distinct from one another. Draw in pure grayscale (black ink on white with gray "
        "shading only) with no color anywhere, including signs, clothing and objects, and make the four "
        "options distinguishable by shapes, objects and actions, never by color.\n\n"
        "Conversation context:\n" + context + "\n\n"
        "Arrange the four scenes in a 2×2 grid, in the order given: top-left, top-right, "
        "bottom-left, bottom-right. Mark the upper-left corner of each panel with its "
        "corresponding numeral 1, 2, 3 or 4. Do not include any other text, words or signage. "
        "Use minimal, clean outlines, following the attached illustrations as style references.\n\n"
        "Scene options:\n" + scenes,
        _COMIC_REFERENCES,
    )

def _extract_questions_qa_lines(data, limit):
    output_lines = []

    for result in data:
        # Case 1: result contains a list of questions
        if "questions" in result:
            for q in result["questions"]:
                question = q.get("html_question", "")
                choices = "|".join(q.get("choices", []))
                correct_answer = q.get("correct_answer", "")
                output_lines.append(f"q:{question}")
                output_lines.append(f"a:{choices}")
                # output_lines.append(f"c:{correct_answer}")

        # Case 2: follow-up question
        elif "follow_up" in result:
            question = result.get("follow_up", "")
            choices = "|".join(result.get("choices", []))
            correct_answer = result.get("correct_answer", "")
            output_lines.append(f"q:{question}")
            output_lines.append(f"a:{choices}")
            # output_lines.append(f"c:{correct_answer}")

        # Case 3: single question
        elif "html_question" in result:
            question = result.get("html_question", "")
            choices = "|".join(result.get("choices", []))
            correct_answer = result.get("correct_answer", "")
            output_lines.append(f"q:{question}")
            output_lines.append(f"a:{choices}")
            # output_lines.append(f"c:{correct_answer}")

    # Keep only the latest 20 QA pairs → 40 lines
    if len(output_lines) > limit:
        output_lines = output_lines[-limit:]

    return "\n".join(output_lines)
