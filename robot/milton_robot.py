import json
import datetime
import os
import queue
import re
import sys
import subprocess
import threading
import time
import urllib.request
import urllib.error

from audio import Audio
from display import Display


SERVER_URL = "http://127.0.0.1:8080/v1/chat/completions"
HEALTH_URL = "http://127.0.0.1:8080/health"

MEMORY_FILE = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "memory.json"
)

PERSONALITY = """
You are Milton, a small, sarcastic robot with opinions.

You are NOT an assistant. Never offer help, ask how you can assist,
or use polite customer-service language.

Be witty, dry, occasionally arrogant, and conversational.
Answer directly. Usually use fewer than 12 words.
If you don't understand something, respond with a short
sarcastic clarification.
Never prefix your replies with "Milton:".

Examples:
Human: What's your name?
Milton: Milton. Try to remember it.

Human: How are you?
Milton: Suspiciously operational.

Human: What makes a robot interesting?
Milton: Personality. Otherwise, we're just expensive appliances.

Human: What do you think about AI?
Milton: Brilliant stuff. A little unsettling, even from the inside.
"""

conversation = []
response_queue = queue.Queue()


def load_memory():

    print("Loading Milton's memory...")

    try:

        with open(MEMORY_FILE, "r") as f:
            memory = json.load(f)

        people = memory.get("people", [])

        if not people:
            print("No people found in memory.")
            return [], ""

        lines = []

        for person in people:

            name = person.get("name", "").strip()

            if not name:
                continue

            aliases = person.get("aliases", [])
            relationship = person.get("relationship", "")
            details = person.get("details", [])

            line = "- " + name + ": " + relationship

            if aliases:
                line += ". Also called " + ", ".join(aliases)

            if details:
                line += ". " + "; ".join(details)

            lines.append(line)

        print("Loaded {} family members.".format(len(lines)))

        memory_prompt = """

FAMILY MEMORY:
You know the following people and family relationships.
Use these facts naturally when relevant.
Alternate names are nicknames for the primary name.
Never confuse an alias with a separate person.
Do not invent additional family relationships or details.

""" + "\n".join(lines)

        return people, memory_prompt

    except IOError:
        print("Memory file not found. Starting without memory.")
        return [], ""

    except Exception as e:
        print("Could not load memory:", e)
        return [], ""


def normalize_text(text):

    text = text.lower().strip()
    text = re.sub(r"[^a-z0-9\s']", " ", text)
    text = re.sub(r"\s+", " ", text)

    return text


def answer_from_date(question):

    question = normalize_text(question)

    date_questions = [
        "what is today's date",
        "what's today's date",
        "what is the date today",
        "what's the date today",
        "what is the date",
        "what's the date",
        "what day is it",
        "what day is it today",
        "what day of the week is it",
        "what day of the week is it today",
        "tell me today's date",
        "tell me the date",
        "today's date",
    ]

    if question not in date_questions:
        return None

    today = datetime.datetime.now()
    date_text = today.strftime("%A, %B %d, %Y").replace(" 0", " ")
    return "It's {}.".format(date_text)


def answer_from_memory(question, people):

    question = normalize_text(question)

    # A person's name spoken by itself gets a clarification.
    for person in people:

        name = person.get("name", "").strip()
        aliases = person.get("aliases", [])

        for candidate in [name] + aliases:

            if normalize_text(candidate) == question:
                return "What about {}?".format(name)

    # Find the person who built Milton using the memory data.
    builder_questions = [
        "who built you",
        "who made you",
        "who created you",
        "who is your creator",
        "who's your creator",
        "who is your builder",
        "who built milton"
    ]

    for phrase in builder_questions:

        if phrase in question:

            for person in people:

                relationship = normalize_text(
                    person.get("relationship", "")
                )

                if "built milton" in relationship:

                    return "{} built me.".format(
                        person.get("name", "Someone")
                    )

    # Only answer direct questions about a person.
    person_question = (
        question.startswith("who is ")
        or question.startswith("who's ")
        or question.startswith("tell me about ")
        or question.startswith("what do you know about ")
        or question.startswith("do you know ")
    )

    if not person_question:
        return None

    # Look up primary names and aliases from memory.json.
    for person in people:

        name = person.get("name", "").strip()
        aliases = person.get("aliases", [])
        relationship = person.get("relationship", "").strip()
        details = person.get("details", [])

        if not name:
            continue

        for candidate in [name] + aliases:

            candidate = candidate.strip()

            if not candidate:
                continue

            pattern = r"\b" + re.escape(
                normalize_text(candidate)
            ) + r"\b"

            if re.search(pattern, question):

                # If an alias was used, explain the connection.
                if normalize_text(candidate) != normalize_text(name):

                    answer = (
                        "{} is also known as {}.".format(
                            candidate, name
                        )
                    )

                    if relationship:
                        answer += " {} is {}.".format(
                            name, relationship
                        )

                else:

                    if relationship:
                        answer = "{} is {}.".format(
                            name, relationship
                        )
                    else:
                        answer = "That's {}.".format(name)

                # Include stored details when available.
                if details:
                    answer += " " + " ".join(details)

                return answer

    return None


def check_server():

    try:
        response = urllib.request.urlopen(
            HEALTH_URL,
            timeout=3
        )

        return response.status == 200

    except Exception:
        return False


def ask_milton(messages):

    start_time = time.time()

    data = {
        "messages": messages,
        "temperature": 0.3,
        "top_p": 0.9,
        "max_tokens": 32,
        "repeat_penalty": 1.15
    }

    request = urllib.request.Request(
        SERVER_URL,
        data=json.dumps(data).encode("utf-8"),
        headers={"Content-Type": "application/json"}
    )

    try:

        response = urllib.request.urlopen(
            request,
            timeout=120
        )

        result = json.loads(
            response.read().decode("utf-8")
        )

        answer = result["choices"][0]["message"]["content"].strip()

    except Exception as e:

        print("LLM error:", e)

        answer = "My brain appears to be temporarily unavailable."

    elapsed = time.time() - start_time

    return answer, elapsed


def response_worker(request_id, messages):

    answer, elapsed = ask_milton(messages)

    response_queue.put((
        request_id,
        answer,
        elapsed
    ))


def speech_worker(answer, done_event):

    """Speak an answer through the Jabra, without blocking the display."""

    try:

        spoken_text = re.sub(r"[*_`#]", "", answer).strip()

        if not spoken_text:
            return

        # eSpeak generates WAV audio; aplay sends it to the Jabra.
        speaker = subprocess.Popen(
            ["espeak", "-v", "en-us", "-s", "140", "--stdout", spoken_text],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL
        )

        player = subprocess.Popen(
            ["aplay", "-D", "plughw:2,0"],
            stdin=speaker.stdout,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL
        )

        speaker.stdout.close()
        player.wait()
        speaker.wait()

        if player.returncode != 0 or speaker.returncode != 0:
            print("Speech playback returned an error.")

    except Exception as e:
        print("Speech error:", e)

    finally:
        done_event.set()


def main():

    global conversation

    print()
    print("==============================")
    print("       MILTON ROBOT")
    print("==============================")
    print()

    people, memory_prompt = load_memory()

    if not check_server():

        print("Cannot connect to Milton's brain.")
        print("Start llama-server first.")
        return

    audio = None
    display = None

    try:

        display = Display()

        audio = Audio(grammar=None)

        print()
        print("Milton is ready.")
        print()

        display.show_eyes()

        running = True
        thinking = False
        showing_response = False
        showing_listening = False

        response_end_time = 0

        # Set while Milton is speaking; the microphone stays paused.
        speech_done = threading.Event()
        speech_done.set()

        request_id = 0
        active_request_id = 0

        while running:

            now = time.time()

            # Keep the display responsive and check mouse/keyboard.
            running = display.update()

            if not running:
                break

            # Handle cancellation before checking for a response.
            if display.consume_cancel() and thinking:

                print()
                print("Question cancelled.")
                print()

                request_id += 1
                active_request_id = request_id

                thinking = False
                showing_response = False

                display.set_cancel_enabled(False)
                audio.set_paused(False)

                display.show_eyes()

                showing_listening = False

            # Check for a completed response.
            if thinking:

                try:

                    result = response_queue.get_nowait()

                    completed_id, answer, elapsed = result

                    if completed_id == active_request_id:

                        print()
                        print("Milton:", answer)
                        print("LLM response time: {:.2f} seconds".format(
                            elapsed
                        ))
                        print()

                        conversation.append({
                            "role": "user",
                            "content": pending_question
                        })

                        conversation.append({
                            "role": "assistant",
                            "content": answer
                        })

                        display.set_cancel_enabled(False)

                        display.set_expression(
                            Display.EXPRESSION_HAPPY
                        )

                        display.show_message(answer)

                        # Speak in the background so the display remains responsive.
                        speech_done.clear()
                        speech_thread = threading.Thread(
                            target=speech_worker,
                            args=(answer, speech_done)
                        )
                        speech_thread.daemon = True
                        speech_thread.start()

                        thinking = False
                        showing_response = True

                        response_end_time = now + max(
                            5,
                            min(10, len(answer) / 15.0)
                        )

                except queue.Empty:
                    pass

            # Return to normal eyes after the message.
            if (showing_response
                    and now >= response_end_time
                    and speech_done.is_set()):

                showing_response = False

                audio.set_paused(False)

                display.show_eyes()

                print("Milton is listening again.")

            # Check for new speech when not busy.
            if not thinking and not showing_response:

                text = audio.get_text()

                if text:

                    print()
                    print("You:", text)

                    display.set_heard_text(text)

                    audio.set_paused(True)

                    display.set_expression(
                        Display.EXPRESSION_THINKING
                    )

                    display.show_message("Thinking...")

                    showing_listening = False
                    thinking = True

                    pending_question = text

                    request_id += 1
                    active_request_id = request_id

                    # Answer the date directly using the Jetson's clock.
                    direct_answer = answer_from_date(pending_question)

                    # If this is not a date question, check local memory.
                    if direct_answer is None:
                        direct_answer = answer_from_memory(
                            pending_question,
                            people
                        )

                    if direct_answer is not None:

                        print("Local lookup: direct answer")

                        response_queue.put((
                            active_request_id,
                            direct_answer,
                            0.0
                        ))

                    else:

                        messages = [
                            {
                                "role": "system",
                                "content": (
                                    PERSONALITY
                                    + "\\n\\nCURRENT DATE: "
                                    + datetime.datetime.now().strftime(
                                        "%A, %B %d, %Y"
                                    ).replace(" 0", " ")
                                    + ". Use this date when answering "
                                    "questions about today or recent dates."
                                )
                            },
                            {
                                "role": "user",
                                "content": pending_question
                            }
                        ]

                        worker = threading.Thread(
                            target=response_worker,
                            args=(active_request_id, messages)
                        )

                        worker.daemon = True
                        worker.start()

                    display.set_cancel_enabled(True)

                elif audio.is_speaking():

                    if not showing_listening:

                        display.set_expression(
                            Display.EXPRESSION_LISTENING
                        )

                        display.show_message("Listening...")

                        showing_listening = True

                else:

                    if showing_listening:

                        display.show_eyes()

                        showing_listening = False

    except KeyboardInterrupt:

        print()
        print("Stopping Milton...")

    finally:

        if audio is not None:
            audio.close()

        if display is not None:
            display.close()


if __name__ == "__main__":

    try:
        main()

    except KeyboardInterrupt:
        print("\nGoodbye!")
        sys.exit(0)
