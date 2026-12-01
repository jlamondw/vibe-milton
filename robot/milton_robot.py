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

        if not isinstance(memory, dict):
            memory = {}

        memory.setdefault("people", [])
        memory.setdefault("todos", [])

        if not isinstance(memory["people"], list):
            memory["people"] = []

        if not isinstance(memory["todos"], list):
            memory["todos"] = []

        print("Loaded {} family members and {} to-do items.".format(
            len(memory["people"]),
            len([item for item in memory["todos"]
                 if not item.get("done", False)])
        ))

        return memory

    except IOError:
        print("Memory file not found. Starting with empty memory.")
        return {"people": [], "todos": []}

    except Exception as e:
        print("Could not load memory:", e)
        return {"people": [], "todos": []}


def save_memory(memory):

    temp_file = MEMORY_FILE + ".tmp"

    try:
        with open(temp_file, "w") as f:
            json.dump(memory, f, indent=2, ensure_ascii=False)
            f.write("\n")

        os.replace(temp_file, MEMORY_FILE)
        return True

    except Exception as e:
        print("Could not save memory:", e)

        try:
            if os.path.exists(temp_file):
                os.remove(temp_file)
        except Exception:
            pass

        return False


def normalize_text(text):

    text = text.lower().strip()
    text = re.sub(r"[^a-z0-9\s']", " ", text)
    text = re.sub(r"\s+", " ", text).strip()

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




def normalize_task_key(text):
    """Return task words with common speech-recognition variations folded."""
    text = normalize_text(text)
    words = []
    variations = {
        "changing": "change",
        "changed": "change",
        "changes": "change",
        "oils": "oil",
    }
    ignored = set(["the", "a", "an", "my", "to", "do", "list", "please"])
    for word in text.split():
        word = variations.get(word, word)
        if word not in ignored:
            words.append(word)
    return set(words)


def find_person_in_text(text, people):
    """Find a known person's name or alias at the start of a phrase."""

    normalized = normalize_text(text)

    for person in people:
        name = person.get("name", "").strip()
        aliases = person.get("aliases", [])

        for candidate in [name] + aliases:
            candidate = candidate.strip()

            if not candidate:
                continue

            normalized_candidate = normalize_text(candidate)

            if normalized.startswith(normalized_candidate + " "):
                remainder = normalized[len(normalized_candidate):].strip()
                return person, remainder

    return None, normalized


def handle_memory_command(question, memory):
    """Handle explicit save/list/complete/remove commands locally."""

    raw = question.strip()
    normalized = normalize_text(raw)
    people = memory.get("people", [])
    todos = memory.setdefault("todos", [])

    # List outstanding tasks.
    list_phrases = [
        "what are my to dos",
        "what are my todos",
        "what is on my to do list",
        "what's on my to do list",
        "whats on my to do list",
        "what is on my todo list",
        "whats on my todo list",
        "list my tasks",
        "list my to dos",
        "show my to dos",
        "show my todos"
    ]

    if normalized in [normalize_text(p) for p in list_phrases]:
        outstanding = [item.get("task", "") for item in todos
                       if not item.get("done", False)]
        if not outstanding:
            return "Your to-do list is empty. Miraculous."

        return "You need to: " + "; ".join(outstanding) + "."

    # Add a to-do only when explicitly requested.
    todo_prefixes = [
        "remember that i need to ",
        "remember i need to ",
        "remember that i have to ",
        "remember i have to ",
        "add a to do ",
        "add a todo ",
        "add to my to do list ",
        "add to my todo list ",
        "add a to do: ",
        "add a todo: "
    ]

    for prefix in todo_prefixes:
        if normalized.startswith(prefix):
            task = raw[len(prefix):].strip(" .")
            if not task:
                return "What exactly am I supposed to remember?"

            task_key = normalize_text(task)
            for item in todos:
                if normalize_text(item.get("task", "")) == task_key:
                    return "That's already on your list. I do pay attention."

            todos.append({"task": task, "done": False})
            if save_memory(memory):
                return "Fine. I'll remember that."
            todos.pop()
            return "I couldn't save that. My memory is being difficult."

    # Complete an item.
    complete_prefixes = [
        "mark as done ", "mark ", "complete ", "finish ",
        "i finished ", "i completed "
    ]

    for prefix in complete_prefixes:
        if normalized.startswith(prefix):
            target = normalized[len(prefix):].strip()
            target = re.sub(r"^(.*) as done$", r"\1", target)
            for item in todos:
                task_key = normalize_text(item.get("task", ""))
                if (not item.get("done", False)
                        and target
                        and (target in task_key or task_key in target)):
                    item["done"] = True
                    if save_memory(memory):
                        return "Done. One less thing for the human."
                    item["done"] = False
                    return "I couldn't update my memory."
            return "I can't find that task on your list."

    # Remove an item. Strip command wording, then compare simplified task
    # words so Vosk variations such as "changing oil" match "change the oil".
    remove_prefixes = [
        "remove the to do ", "remove the todo ",
        "delete the to do ", "delete the todo ",
        "remove ", "delete ", "take off "
    ]

    for prefix in remove_prefixes:
        if normalized.startswith(prefix):
            target = normalized[len(prefix):].strip()
            target = re.sub(
                r"\s+(from|off) my (to do|todo|to dos|todos) list$",
                "", target
            ).strip()
            target = re.sub(r"^(the|a|an)\s+", "", target)
            target_key = normalize_task_key(target)

            if not target_key:
                return "Which task should I remove?"

            matches = []
            for index, item in enumerate(todos):
                if item.get("done", False):
                    continue
                task_key = normalize_task_key(item.get("task", ""))
                if target_key == task_key:
                    matches.append(index)
                elif (target_key.issubset(task_key)
                      and len(target_key) >= 2):
                    matches.append(index)

            if len(matches) == 1:
                index = matches[0]
                removed = todos.pop(index)
                if save_memory(memory):
                    return "Removed. It never stood a chance."
                todos.insert(index, removed)
                return "I couldn't update my memory."

            if len(matches) > 1:
                return "That matches more than one task. Be more specific."

            return "I can't find that task on your list."

    # Save a fact about an existing person.
    save_prefixes = ["remember that ", "remember "]
    for prefix in save_prefixes:
        if normalized.startswith(prefix):
            remainder_raw = raw[len(prefix):].strip()
            person, fact = find_person_in_text(remainder_raw, people)

            if person is not None and fact:
                details = person.setdefault("details", [])
                fact_key = normalize_text(fact)

                if any(normalize_text(existing) == fact_key
                       for existing in details):
                    return "I already know that. Try to keep up."

                # Keep the user's original capitalization and punctuation.
                fact_text = remainder_raw[len(
                    remainder_raw.split()[0]
                ):].strip()
                # Use the normalized remainder when punctuation/case makes
                # the original boundary ambiguous.
                if not fact_text:
                    fact_text = fact

                details.append(fact_text.rstrip(".") + ".")
                if save_memory(memory):
                    return "Fine. I'll remember that."
                details.pop()
                return "I couldn't save that. My memory is being difficult."

            # Don't mistake a to-do or an unknown person for a person fact.
            if normalized.startswith(("remember that i ", "remember i ")):
                return None

            if remainder_raw:
                return "Who should I remember that about?"

    return None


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
        or question.startswith("what do you remember about ")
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

    memory = load_memory()
    people = memory.get("people", [])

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

                    # Handle explicit memory commands locally first.
                    direct_answer = handle_memory_command(
                        pending_question,
                        memory
                    )

                    # Date and known-person questions are also local lookups.
                    if direct_answer is None:
                        direct_answer = answer_from_date(pending_question)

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
