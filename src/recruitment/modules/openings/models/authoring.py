from pydantic import Field

from recruitment.common.models.contracts import StrictModel


class JobBrief(StrictModel):
    title: str = Field(min_length=2, max_length=200)
    brief: str = Field(min_length=20, max_length=10000)


class JobDraft(StrictModel):
    title: str
    description: str
    requirements: str
    questions: list[str]


class QuestionBrief(StrictModel):
    context: str = Field(min_length=20, max_length=12000)
    difficulty: str = Field(pattern="^(junior|intermediate|senior)$")


class QuestionDraft(StrictModel):
    questions: list[str] = Field(min_length=1, max_length=10)
    evaluation_guidance: list[str] = Field(max_length=10)
