import importlib
import json
import logging
import time
import uuid
from typing import *
from tqdm import tqdm
from graphs.common.GraphBuilder import GraphBuilder
from graphs.common.JLPTTaskFactory import JLPTTaskFactory
from libs.CosmosMongoDB import CosmosMongoDB
from libs.LLMs import *

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
from libs.Utils import _load_vocab_and_resources, _extract_questions_qa_lines
from graphs.common.Schema import Outline, ExamType
from libs.Logger import logger
from libs.Utils import render_to_html

from dotenv import load_dotenv
load_dotenv()

class ExamGenerator:
    def __init__(self, level: str, exam_type: ExamType, task_id: Optional[str] = None):
        self.level = level
        self.exam_type = exam_type
        self.task_id = task_id if task_id else str(uuid.uuid1())
        self.vocab, self.topics, self.grammar = self._load_resources()

    def _write_paper(self, initial_outline: Any) -> Dict[str, Any] | None:
        outliner_json = initial_outline.model_dump_json()
        data = json.loads(outliner_json)

        output_data = {
            "_id": self.task_id,
            "level": self.level,
            "type": self.exam_type,
            "sections": []
        }

        # global live results for the entire paper
        live_results = []

        start_time = time.time()
        outliner = importlib.import_module(f"graphs.{self.level}.outliner")
        instruction = getattr(outliner, f"{self.exam_type.lower()}_instruction")

        for section in data['sections']:

            output_section = {
                'section_title': section['section_title'],
                'subsections': []
            }

            # -------------------------------------------------------------------
            # Shared sequence for ONLY topic_understanding_txt / topic_understanding_img
            # -------------------------------------------------------------------
            shared_topic_understanding_seq = 1

            for subsection in tqdm(section['subsections'], desc=f"Processing {section['section_title']}"):

                function_name = subsection['subsection_title']
                questions = subsection['question_topics']

                is_topic_understanding = function_name in {
                    "topic_understanding_txt", "topic_understanding_img"
                }
                start_seq = shared_topic_understanding_seq if is_topic_understanding else 1
                handler = JLPTTaskFactory(graph=GraphBuilder(exam_uid=self.task_id), level=self.level)
                instruction_line = "\n".join(
                    line.strip() for line in instruction.splitlines()
                    if f"({function_name})" in line
                ) or subsection.get('description', '')

                if questions:
                    max_attempts = 3
                    for attempt in range(max_attempts):
                        try:
                            results = handler.generate_subsection(
                                subsection, instruction_line,
                                gan_history=_extract_questions_qa_lines(live_results, 40),
                                start_seq=start_seq,
                            )
                            if len(results) != len(questions):
                                raise ValueError("Result count does not match the subsection outline")
                            break
                        except Exception as e:
                            logger.error(
                                "Error generating subsection %s (attempt %s/%s): %s",
                                function_name, attempt + 1, max_attempts, e, exc_info=True,
                            )
                            if attempt == max_attempts - 1:
                                return None
                            time.sleep(30)

                    for question, result in zip(questions, results):
                        question['result'] = result
                    live_results.extend(results)
                    if is_topic_understanding:
                        shared_topic_understanding_seq += len(results)

                # store subsection output
                output_section['subsections'].append({
                    'subsection_title': subsection['subsection_title'],
                    'description': subsection['description'],
                    'question_topics': questions
                })

            output_data['sections'].append(output_section)

        end_time = time.time()
        logger.info(f"Total execution time: {end_time - start_time:.2f} seconds")

        return output_data

    def _load_resources(self) -> Tuple[Dict[str, Any], list, list]:
        """Load vocab, topics, and grammar for the exam level."""
        return _load_vocab_and_resources(self.level)

    def _generate_outline(self, instruction: Any) -> Outline | None:
        max_retries = 3
        outline = None

        for attempt in range(1, max_retries + 1):
            try:
                generate_outline = instruction | gen_outline_llm.with_structured_output(Outline)
                outline = generate_outline.invoke({
                    "topic_list": self.topics,
                    "vocab_dict": self.vocab,
                    "grammar_list": self.grammar
                })
                logger.info("Outline of the exam:\n\n%s", outline.as_str)
                return outline

            except Exception as e:
                logger.error(
                    "Attempt %s/%s failed for exam_uid=%s: %s",
                    attempt, max_retries, self.task_id, e, exc_info=True
                )

                if attempt < max_retries:
                    delay = 2 ** attempt  # exponential backoff: 2s, 4s, ...
                    time.sleep(delay)
                else:
                    logger.error("All retries failed for exam_uid=%s", self.task_id)
                    return None

    # def _generate_paper(self, instruction: Any):
    #     """
    #     Generate an exam outline, build paper, and store it in DB.
    #     Returns: (outline, output_data)
    #     Raises: Exception → so Celery marks the job as FAILED
    #     """
    #     project_path = os.environ['PROJECT_PATH']
    #
    #     # --- Step 1: Generate outline ---
    #     try:
    #         outline = self._generate_outline(instruction)
    #     except Exception as e:
    #         logger.error(
    #             "Failed to generate exam outline for level '%s' and exam_type '%s': %s",
    #             self.level, self.exam_type, e,
    #         )
    #         # ❗ Force Celery task failure
    #         raise RuntimeError(f"Failed to generate outline: {e}")
    #
    #     # If outline generator returned None → also fail
    #     if outline is None:
    #         raise RuntimeError("Outline generation returned None")
    #
    #     # --- Step 2: Generate exam paper ---
    #     try:
    #         output_data = self._write_paper(outline)
    #
    #         if output_data is None:
    #             # _write_paper() returns None when retry fails
    #             logger.error("Paper generation returned None")
    #         return outline, None
    #
    #         # Save HTML (debug output)
    #         filename = f"{project_path}/output/JLPT_{self.level}_{self.task_id}.html"
    #         html_output = render_to_html(output_data['sections'])
    #
    #         with open(filename, "w", encoding="utf-8") as file:
    #             file.write(html_output)
    #
    #         return outline, output_data
    #
    #     except Exception as e:
    #         logger.error(
    #             "Failed to generate and store paper for exam_uid=%s: %s",
    #             self.task_id, e, exc_info=True
    #         )
    #         # ❗ Force Celery task failure
    #         raise RuntimeError(f"Failed to generate paper: {e}")




