"""An opt-in, single-choice presentation for an interview's first question."""

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class FirstQuestionPresentation(BaseModel):
    """Unconfirmed suggestions; the answer, not this object, carries intent."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    question: str = Field(min_length=1, max_length=2000)
    choices: tuple[str, ...] = Field(min_length=2, max_length=4)
    direct_input_label: str = Field(min_length=1, max_length=300)

    @field_validator("question", "direct_input_label")
    @classmethod
    def nonblank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value

    @field_validator("choices")
    @classmethod
    def choices_valid(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = tuple(value.strip() for value in values)
        if any(
            not value or len(value) > 300 or "\n" in value or value.isdecimal() for value in cleaned
        ):
            raise ValueError("each choice must be one nonblank line")
        if len({value.casefold() for value in cleaned}) != len(cleaned):
            raise ValueError("choices must be distinct")
        return cleaned

    @model_validator(mode="after")
    def avoid_choice_collision(self) -> "FirstQuestionPresentation":
        if self.direct_input_label.casefold() in {value.casefold() for value in self.choices}:
            raise ValueError("direct input label must not duplicate a choice")
        if "\n" in self.question or any(
            choice.casefold() in self.question.casefold() for choice in self.choices
        ):
            raise ValueError("question must not embed choice text")
        return self

    def render(self) -> str:
        lines = [self.question, *(f"{i}. {choice}" for i, choice in enumerate(self.choices, 1))]
        lines.append(self.direct_input_label)
        return "\n".join(lines)


FIRST_QUESTION_INSTRUCTION = (
    "Respond with a JSON object only, with exactly these keys: question (one clear "
    "requirements question), choices (2 to 4 concise, distinct possible answers), "
    "direct_input_label (an invitation to type a different answer). Use the user's "
    "language. Choices are tentative suggestions, not the user's decisions. "
    "Do not include recommendations, markdown, or extra keys."
)
