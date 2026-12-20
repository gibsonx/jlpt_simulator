import json
import re
from html import unescape
from functools import lru_cache
from typing import Annotated, List
from typing_extensions import TypedDict
from pydantic import TypeAdapter

from graphs.common.GraphBuilder import *
from libs.Utils import _generate_dialogue,_generate_express,_generate_multi_dialogue, _generate_image, _generate_comic_strip
from graphs.common.Schema import *
load_dotenv()

# Each outline topic produces one result; passage results retain their nested questions.
SUBSECTION_OUTPUT_TYPES = {
    **{name: SimpleChoiceQuestionOutput for name in (
        "kanji_reading", "write_kanji", "word_meaning", "synonym_substitution",
        "word_usage", "words_collocation", "sentence_grammar", "sentence_sort",
    )},
    **{name: MultipleQuestionOutput for name in (
        "sentence_structure", "short_passage_narrative_read", "short_passage_mail_read",
        "short_passage_notification_read", "midsize_passage_read", "comprehensive_read",
        "long_passage_read", "understanding_read", "info_retrieval",
    )},
    **{name: ListenSingleChoiceOutput for name in (
        "topic_understanding_img", "topic_understanding_txt", "keypoint_understanding",
        "summary_understanding",
    )},
    "active_expression": ImageListenQuestionOutput,
    "immediate_ack": ListenImmediateQuestionOutput,
    "comprehensive_expression_listen_answer": ListenMultiPersonOutput,
    "comprehensive_expression_show_answer": ListenMultiPersonAndQuestionOutput,
}


@lru_cache(maxsize=None)
def subsection_output_schema(output_cls):
    """Build a homogeneous, indexed batch schema without changing stored results."""
    class IndexedResult(TypedDict):
        outline_index: Annotated[int, "1-based index of the outline topic"]
        result: output_cls

    class SubsectionOutput(TypedDict):
        results: List[IndexedResult]

    return SubsectionOutput


def _info_retrieval_has_letter_labels(value):
    """Recognize standalone A–D labels without matching letters in HTML tags or words."""
    text = unescape(re.sub(r"<[^>]*>", " ", value))
    return bool(re.search(r"(?<![A-Za-z])[A-DＡ-Ｄ](?![A-Za-z])", text))


def validate_subsection_results(formatted, topics, output_cls, name=None):
    """Validate shape and map each result to its original outline entry."""
    parsed = TypeAdapter(subsection_output_schema(output_cls)).validate_python(formatted, strict=True)
    results = parsed["results"]
    indices = [item["outline_index"] for item in results]
    if len(indices) != len(topics) or set(indices) != set(range(1, len(topics) + 1)):
        raise ValueError("Subsection results must contain every outline index exactly once")

    ordered = [item["result"] for item in sorted(results, key=lambda item: item["outline_index"])]
    for topic, result in zip(topics, ordered):
        if name == "info_retrieval" and _info_retrieval_has_letter_labels(result["html_article"]):
            raise ValueError("info_retrieval article must not use A–D labels")
        if "questions" in result:
            choices = result["questions"]
        elif "listen_questions" in result:
            choices = result["listen_questions"]
        else:
            choices = [result]
        if not choices:
            raise ValueError("A result has no questions")
        for question in choices:
            options = question["choices"]
            answer = question["correct_answer"]
            expected_options = 3 if name in {"active_expression", "immediate_ack"} else 4
            if name is not None and len(options) != expected_options:
                raise ValueError(f"{name} requires {expected_options} choices per question")
            if not options or not 1 <= answer <= len(options):
                raise ValueError("Correct answer is outside the available choices")
            if name == "info_retrieval":
                fields = [question["html_question"], *options]
                if not all(isinstance(text, str) for text in fields):
                    raise ValueError("info_retrieval questions and choices must be text")
                if any(_info_retrieval_has_letter_labels(text) for text in fields):
                    raise ValueError("info_retrieval questions and choices must not use A–D labels")

        answer_seq = topic.get("correct_answer_seq")
        if answer_seq:
            try:
                expected = [int(value.strip()) for value in str(answer_seq).split(",")]
            except ValueError as exc:
                raise ValueError(f"Invalid correct_answer_seq: {answer_seq!r}") from exc
            if [question["correct_answer"] for question in choices] != expected:
                raise ValueError("Generated answers do not match the outline's correct_answer_seq")
    return ordered


class JLPTTaskFactory:
    """
    Factory for generating JLPT exam tasks.
    Each task method builds the agent, invokes the graph, and returns the formatted output.
    """

    def __init__(self, graph, level):
        """
        :param graph: ExamTaskgraph instance
        :param level: JLPT level (e.g., "n5", "n4", "n3", "n2", "n1")
        """
        self.graph = graph
        self.level = level
        self.prompts_module = self._import_prompts(level)

    def _import_prompts(self, level: str):
        """Dynamically import prompt set for the given level (n5–n1)."""
        import importlib
        return importlib.import_module(f"graphs.{level}.prompts")

    def generate_subsection(self, subsection, instruction, gan_history="", start_seq=1):
        """Generate and review all outlined topics in one graph invocation."""
        name = subsection["subsection_title"]
        topics = subsection["question_topics"]
        if not topics:
            return []
        if name not in SUBSECTION_OUTPUT_TYPES:
            raise ValueError(f"Unknown subsection: {name}")

        prompt_name = "actively_expression" if name == "active_expression" else name
        prompt = getattr(self.prompts_module, f"{prompt_name}_teacher_prompt", None)
        example = getattr(self.prompts_module, f"{prompt_name}_example", None)
        reflection = getattr(self.prompts_module, f"{prompt_name}_reflection_prompt", "")
        if name == "topic_understanding_img" and (prompt is None or example is None):
            # N4/N5 have no image-specific prompt; retain their own difficulty
            # and dialogue instructions while making choices image descriptions.
            prompt = self.prompts_module.topic_understanding_txt_teacher_prompt + (
                "\nFor this image-based question, write each answer choice as an "
                "English visual scene description suitable for generating a picture."
            )
            example = self.prompts_module.topic_understanding_txt_example
        if prompt is None or example is None:
            raise ValueError(f"Missing prompt or example for {self.level}/{name}")
        output_cls = SUBSECTION_OUTPUT_TYPES[name]

        batch_instructions = """
SUBSECTION TASK: Apply the preceding single-question instructions independently to
EVERY topic in the user's outline, in one complete subsection. Treat the number of
outline entries as the exact batch size, even if an instruction line specifies a
different count. Where multiple instruction lines are supplied, use the line matching
the outline description; they describe separate subsections. The outline and
subsection instruction take precedence over conflicting single-question counts or
answer positions in the preceding prompt. Produce exactly one complete result for
each outline topic, even when a result contains an article with multiple questions.
Keep each topic, its grammar, and its correct_answer_seq associated with its own
result; the sequence gives the desired correct option for each nested question.
If the sequence is absent, follow the subsection instruction and task prompt.
active_expression and immediate_ack require exactly 3 choices per question; other
subsections require 4. For image listening, choices must describe picture scenes.
Label each complete result with its 1-based outline_index, so the formatter can map
it back to the outline. Do not put the index into the question text itself.
Avoid repetition both within this subsection and against Historical Generation.
When revising, return the entire subsection, including all unchanged results.
Historical Generation: {gan_history}
"""
        review_instructions = (reflection + "\nReview the complete subsection together. "
            "Verify every outline topic, its grammar and answer positions, the "
            "subsection instruction, question count, and duplication between questions.")
        if name == "info_retrieval":
            review_instructions += (
                "\nThe article, questions and answer choices must not use A–D as "
                "labels. Require descriptive names instead, with choices in 1–4 order."
            )
        graph = self.graph.build_agent(
            prompt_text=prompt + "\n" + batch_instructions,
            example=example,
            reflection_prompt=review_instructions,
            output_cls=subsection_output_schema(output_cls),
            q_seq="Use the separate correct_answer_seq for each outline topic.",
            gan_history=gan_history,
            grammar="Use the separate grammar for each outline topic, if provided.",
            batch=True,
        )
        request = {
            "subsection_instruction": instruction,
            "subsection_description": subsection.get("description", ""),
            "outline": [dict(outline_index=i, **topic) for i, topic in enumerate(topics, 1)],
        }
        instance = graph.invoke(
            {"messages": [HumanMessage(content=json.dumps(request, ensure_ascii=False))]},
            config={"configurable": {"thread_id": "1"}},
        )
        results = validate_subsection_results(instance["formatted_output"], topics, output_cls, name)
        for offset, result in enumerate(results):
            self._add_subsection_media(name, result, start_seq + offset)
        return results

    def _add_subsection_media(self, name, result, seq):
        """Create listening media only after the whole subsection has been reviewed."""
        if name in {"topic_understanding_img", "topic_understanding_txt",
                    "keypoint_understanding", "summary_understanding"}:
            result["audio"] = _generate_dialogue(
                content=result, type=name, seq=seq, uid=self.graph.exam_uid
            )
        elif name in {"active_expression", "immediate_ack"}:
            result["audio"] = _generate_express(
                content=result, type=name, seq=seq, uid=self.graph.exam_uid
            )
        elif name in {"comprehensive_expression_listen_answer", "comprehensive_expression_show_answer"}:
            result["audio"] = _generate_multi_dialogue(
                content=result, type=name, seq=seq, uid=self.graph.exam_uid
            )
        if name in {"topic_understanding_img", "active_expression"}:
            for attempt in range(3):
                try:
                    result["image"] = (_generate_comic_strip(result) if name == "topic_understanding_img"
                                       else _generate_image(result["background"]))
                    break
                except Exception:
                    if attempt == 2:
                        raise
                    import time
                    time.sleep(5)

    def _run_task(self, prompt, example, reflection_prompt, output_cls, word, q_seq, gan_history: Optional[str] = "", grammar: Optional[str] = None ):
        """Generic task runner."""
        if grammar:
            graph = self.graph.build_agent(
                prompt_text=prompt,
                example=example,
                reflection_prompt=reflection_prompt,
                output_cls=output_cls,
                q_seq=q_seq,
                gan_history=gan_history,
                grammar=grammar
            )
        else:
            graph = self.graph.build_agent(
                prompt_text=prompt,
                example=example,
                reflection_prompt=reflection_prompt,
                output_cls=output_cls,
                q_seq=q_seq,
                gan_history=gan_history
            )

        instance = graph.invoke(
            {"messages": [HumanMessage(content=f"Generate a JLPT question regarding Topic: {word}")]},
            config={"configurable": {"thread_id": "1"}}
        )
        return instance["formatted_output"]

    # =====================
    # Vocabulary Tasks
    # =====================
    def kanji_reading(self, word, q_seq = "4", gan_history: Optional[str] = ""):
        return self._run_task(
            prompt=self.prompts_module.kanji_reading_teacher_prompt,
            example=self.prompts_module.kanji_reading_example,
            reflection_prompt=self.prompts_module.kanji_reading_reflection_prompt,
            output_cls=SimpleChoiceQuestionOutput,
            word=word,
            q_seq=q_seq,
            gan_history=gan_history
        )

    def write_kanji(self, word, q_seq = "4", gan_history: Optional[str] = ""):
        return self._run_task(
            self.prompts_module.write_kanji_teacher_prompt,
            self.prompts_module.write_kanji_example,
            self.prompts_module.write_kanji_reflection_prompt,
            SimpleChoiceQuestionOutput,
            q_seq,
            word,
            gan_history
        )

    def word_meaning(self, word, q_seq = "4", gan_history: Optional[str] = ""):
        return self._run_task(
            self.prompts_module.word_meaning_teacher_prompt,
            self.prompts_module.word_meaning_example,
            self.prompts_module.word_meaning_reflection_prompt,
            SimpleChoiceQuestionOutput,
            word,
            q_seq,
            gan_history
        )

    def synonym_substitution(self, word, q_seq = "4", gan_history: Optional[str] = "",):
        return self._run_task(
            self.prompts_module.synonym_substitution_teacher_prompt,
            self.prompts_module.synonym_substitution_example,
            self.prompts_module.synonym_substitution_reflection_prompt,
            SimpleChoiceQuestionOutput,
            word,
            q_seq,
            gan_history
        )

    def word_usage(self, word, q_seq = "4", gan_history: Optional[str] = "",):
        return self._run_task(
            self.prompts_module.word_usage_teacher_prompt,
            self.prompts_module.word_usage_example,
            self.prompts_module.word_usage_reflection_prompt,
            SimpleChoiceQuestionOutput,
            word,
            q_seq,
            gan_history
        )

    def words_collocation(self, word, q_seq = "4", gan_history: Optional[str] = "",):
        return self._run_task(
            self.prompts_module.words_collocation_teacher_prompt,
            self.prompts_module.words_collocation_example,
            self.prompts_module.words_collocation_reflection_prompt,
            SimpleChoiceQuestionOutput,
            q_seq,
            word,
            gan_history
        )

    # =====================
    # Sentence Structure Tasks
    # =====================

    def sentence_grammar(self, word, q_seq = "4", gan_history: Optional[str] = "", grammar: Optional[str] = None):
        return self._run_task(
            self.prompts_module.sentence_grammar_teacher_prompt,
            self.prompts_module.sentence_grammar_example,
            self.prompts_module.sentence_grammar_reflection_prompt,
            SimpleChoiceQuestionOutput,
            word,
            q_seq,
            gan_history,
            grammar
        )

    def sentence_sort(self, word, q_seq = "4", gan_history: Optional[str] = "", grammar: Optional[str] = None):
        return self._run_task(
            self.prompts_module.sentence_sort_teacher_prompt,
            self.prompts_module.sentence_sort_example,
            self.prompts_module.sentence_sort_reflection_prompt,
            SimpleChoiceQuestionOutput,
            word,
            q_seq,
            gan_history,
            grammar
        )

    def sentence_structure(self, word, q_seq = "4,1,2,3,3", gan_history: Optional[str] = "", grammar: Optional[str] = None):
        return self._run_task(
            self.prompts_module.sentence_structure_teacher_prompt,
            self.prompts_module.sentence_structure_example,
            self.prompts_module.sentence_structure_reflection_prompt,
            MultipleQuestionOutput,
            word,
            q_seq,
            gan_history,
            grammar
        )

    # =====================
    # Reading Tasks
    # =====================

    def short_passage_narrative_read(self, word, q_seq = "4", gan_history: Optional[str] = "",):
        return self._run_task(
            self.prompts_module.short_passage_narrative_read_teacher_prompt,
            self.prompts_module.short_passage_narrative_read_example,
            self.prompts_module.short_passage_narrative_read_reflection_prompt,
            MultipleQuestionOutput,
            word,
            q_seq,
            gan_history
        )

    def short_passage_mail_read(self, word, q_seq = "4", gan_history: Optional[str] = "",):
        return self._run_task(
            self.prompts_module.short_passage_mail_read_teacher_prompt,
            self.prompts_module.short_passage_mail_read_example,
            self.prompts_module.short_passage_mail_read_reflection_prompt,
            MultipleQuestionOutput,
            q_seq,
            word,
            gan_history
        )

    def short_passage_notification_read(self, word, q_seq = "4", gan_history: Optional[str] = "",):
        return self._run_task(
            self.prompts_module.short_passage_notification_read_teacher_prompt,
            self.prompts_module.short_passage_notification_read_example,
            self.prompts_module.short_passage_notification_read_reflection_prompt,
            MultipleQuestionOutput,
            q_seq,
            word,
            gan_history
        )

    def midsize_passage_read(self, word, q_seq = "3,1,2", gan_history: Optional[str] = "",):
        return self._run_task(
            self.prompts_module.midsize_passage_read_teacher_prompt,
            self.prompts_module.midsize_passage_read_example,
            self.prompts_module.midsize_passage_read_reflection_prompt,
            MultipleQuestionOutput,
            word,
            q_seq,
            gan_history
        )

    def comprehensive_read(self, word, q_seq = "4,1", gan_history: Optional[str] = "",):
        return self._run_task(
            self.prompts_module.comprehensive_read_teacher_prompt,
            self.prompts_module.comprehensive_read_example,
            self.prompts_module.comprehensive_read_reflection_prompt,
            MultipleQuestionOutput,
            word,
            q_seq,
            gan_history
        )

    def long_passage_read(self, word, q_seq = "4,1,2,2", gan_history: Optional[str] = ""):
        return self._run_task(
            self.prompts_module.long_passage_read_teacher_prompt,
            self.prompts_module.long_passage_read_example,
            self.prompts_module.long_passage_read_reflection_prompt,
            MultipleQuestionOutput,
            word,
            q_seq,
            gan_history
        )

    def understanding_read(self, word, q_seq = "3,4,1", gan_history: Optional[str] = ""):
        return self._run_task(
            self.prompts_module.understanding_read_teacher_prompt,
            self.prompts_module.understanding_read_example,
            self.prompts_module.understanding_read_reflection_prompt,
            MultipleQuestionOutput,
            word,
            q_seq,
            gan_history
        )

    def info_retrieval(self, word, q_seq = "3,2", gan_history: Optional[str] = ""):
        return self._run_task(
            self.prompts_module.info_retrieval_teacher_prompt,
            self.prompts_module.info_retrieval_example,
            self.prompts_module.info_retrieval_reflection_prompt,
            MultipleQuestionOutput,
            word,
            q_seq,
            gan_history
        )

    # =====================
    # Listening Tasks
    # =====================

    def topic_understanding_img(self, word, q_seq =  "4", gan_history: Optional[str] = "", seq: int = 1):
        obj = self._run_task(
            self.prompts_module.topic_understanding_img_teacher_prompt,
            self.prompts_module.topic_understanding_img_example,
            self.prompts_module.topic_understanding_img_reflection_prompt,
            ListenSingleChoiceOutput,
            word,
            q_seq,
            gan_history,
        )
        obj["audio"] = _generate_dialogue(content=obj, type="topic_understanding_img", seq=seq, uid=self.graph.exam_uid)

        # Retry logic for image generation
        max_attempts = 3
        for attempt in range(max_attempts):
            try:
                obj["image"] = _generate_comic_strip(obj)
                break
            except Exception as e:
                print(f"Attempt {attempt + 1} failed: {e}")
                if attempt == max_attempts - 1:
                    raise
                import time
                time.sleep(5)
        return obj

    def topic_understanding_txt(self, word, q_seq = "4", gan_history: Optional[str] = "", seq: int = 1):
        obj = self._run_task(
            self.prompts_module.topic_understanding_txt_teacher_prompt,
            self.prompts_module.topic_understanding_txt_example,
            self.prompts_module.topic_understanding_txt_reflection_prompt,
            ListenSingleChoiceOutput,
            word,
            q_seq,
            gan_history,
        )
        obj["audio"] = _generate_dialogue(content=obj, type="topic_understanding_txt", seq=seq, uid=self.graph.exam_uid)
        return obj

    def keypoint_understanding(self, word, q_seq = "4", gan_history: Optional[str] = "", seq: int = 1):
        obj = self._run_task(
            self.prompts_module.keypoint_understanding_teacher_prompt,
            self.prompts_module.keypoint_understanding_example,
            self.prompts_module.keypoint_understanding_reflection_prompt,
            ListenSingleChoiceOutput,
            word,
            q_seq,
            gan_history,
        )
        obj["audio"] = _generate_dialogue(content=obj, type="keypoint_understanding", seq=seq, uid=self.graph.exam_uid)

        return obj

    def summary_understanding(self, word, q_seq = "4",  gan_history: Optional[str] = "", seq: int = 1):
        obj = self._run_task(
            self.prompts_module.summary_understanding_teacher_prompt,
            self.prompts_module.summary_understanding_example,
            self.prompts_module.summary_understanding_reflection_prompt,
            ListenSingleChoiceOutput,
            word,
            q_seq,
            gan_history,
        )
        obj["audio"] = _generate_dialogue(content=obj, type="summary_understanding", seq=seq, uid=self.graph.exam_uid)
        return obj

    def active_expression(self, word, q_seq = "4", gan_history: Optional[str] = "", seq: int = 1):
        obj = self._run_task(
            self.prompts_module.actively_expression_teacher_prompt,
            self.prompts_module.actively_expression_example,
            self.prompts_module.actively_expression_reflection_prompt,
            ImageListenQuestionOutput,
            word,
            q_seq,
            gan_history,
        )
        obj["audio"] = _generate_express(content=obj, type="active_expression", seq=seq, uid=self.graph.exam_uid)

        # Retry logic for image generation
        max_attempts = 3
        for attempt in range(max_attempts):
            try:
                obj["image"] = _generate_image(obj["background"])
                break
            except Exception as e:
                print(f"Attempt {attempt + 1} failed: {e}")
                if attempt == max_attempts - 1:
                    raise
                import time
                time.sleep(5)
        return obj

    def immediate_ack(self, word, q_seq = "4", gan_history: Optional[str] = "", seq: int = 1):
        obj = self._run_task(
            self.prompts_module.immediate_ack_teacher_prompt,
            self.prompts_module.immediate_ack_example,
            self.prompts_module.immediate_ack_reflection_prompt,
            ListenImmediateQuestionOutput,
            word,
            q_seq,
            gan_history,
        )
        obj["audio"] = _generate_express(content=obj, type="immediate_ack", seq=seq, uid=self.graph.exam_uid)
        return obj

    def comprehensive_expression_listen_answer(self, word, q_seq = "4", gan_history: Optional[str] = "", seq: int = 1):
        """
        specific for N2
        :param word:
        :param seq:
        :return:
        """
        obj = self._run_task(
            self.prompts_module.comprehensive_expression_listen_answer_teacher_prompt,
            self.prompts_module.comprehensive_expression_listen_answer_example,
            self.prompts_module.comprehensive_expression_listen_answer_reflection_prompt,
            ListenMultiPersonOutput,
            word,
            q_seq,
            gan_history,
        )
        obj["audio"] = _generate_multi_dialogue(content=obj, type="comprehensive_expression_listen_answer", seq=seq, uid=self.graph.exam_uid)
        return obj

    def comprehensive_expression_show_answer(self, word, q_seq = "4", gan_history: Optional[str] = "", seq: int = 1):
        """
        specific for N2
        :param word:
        :param seq:
        :return:
        """
        obj = self._run_task(
            self.prompts_module.comprehensive_expression_show_answer_teacher_prompt,
            self.prompts_module.comprehensive_expression_show_answer_example,
            self.prompts_module.comprehensive_expression_show_answer_reflection_prompt,
            ListenMultiPersonAndQuestionOutput,
            word,
            q_seq,
            gan_history,
        )
        obj["audio"] = _generate_multi_dialogue(content=obj, type="comprehensive_expression_show_answer", seq=seq, uid=self.graph.exam_uid)
        return obj