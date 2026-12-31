"""What the model fills in when it looks for figures on a slide."""

from typing import Literal

from pydantic import BaseModel, Field, model_validator

from src.figures.figure_kinds import FigureKind


# --- Slide decks: finding circuits on a slide ---------------------------------


# The same kinds the single-image classifier uses (src.figures.figure_kinds).
DiagramType = FigureKind


class DetectedRegion(BaseModel):
    x_min: int = Field(description="Left edge of the box, from 0 (left of the slide) to 1000 (right).")
    y_min: int = Field(description="Top edge of the box, from 0 (top of the slide) to 1000 (bottom).")
    x_max: int = Field(description="Right edge of the box, 0 to 1000.")
    y_max: int = Field(description="Bottom edge of the box, 0 to 1000.")
    kind: Literal["hand_drawn", "printed", "photo", "screenshot", "other"] = Field(
        description="How the diagram was made: hand_drawn (sketch, whiteboard, tablet ink), printed (clean schematic), "
        "photo (photo of paper or a board), screenshot (from a simulator or tool), other."
    )
    in_scope: bool = Field(
        description="True for a digital logic circuit: gates (AND, OR, NOT, NAND, NOR, XOR, XNOR, buffer) and/or "
        "standard digital blocks (multiplexers, demultiplexers, decoders, encoders, half and full adders, adders, "
        "flip-flops, latches, registers, counters, shift registers) joined by wires. False for anything else: analog "
        "circuits, CPU or system block diagrams with unlabelled boxes, waveforms or timing diagrams on their own, "
        "truth tables, K-maps, state diagrams, equations, photos of chips, decoration."
    )
    diagram_type: DiagramType | None = Field(
        default=None,
        description="What kind of figure this is. circuit: a digital logic circuit (see in_scope). flowchart: boxes and "
        "arrows showing steps, decisions or flow. tree: one root, every other node has one parent. bt: a binary tree. "
        "ll: a linked list. chart: a bar, line, pie or scatter chart with axes or a legend. table: rows and columns of "
        "values or text. equation: a math equation or formula. other_diagram: any other diagram with structure worth describing (labelled anatomy or biology "
        "diagram, state or block diagram, timing diagram, analog circuit, K-map, infographic). illustration: a drawing or "
        "painting, a labelled figure of a thing, a comic strip. photograph: a photograph, micrograph, screenshot or "
        "video frame. decorative: a logo, headshot, border or other picture with no instructional content.",
    )
    what: str = Field(description="A few words saying what is in the box, e.g. 'hand-drawn full adder', 'RC low-pass filter'.")
    context: str = Field(
        default="",
        description="One or two sentences copied or condensed from the slide that someone needs to understand this "
        "figure: the slide's title, the figure's caption, or the nearby text that names or explains it. Empty if the "
        "slide gives none. Only text that is on the slide; never invent any.",
    )

    short_alt: str = Field(
        default="",
        description="Alt text for this figure (one or two sentences), written the way the describing instructions "
        "say, using the whole slide for context. Leave empty for a circuit, a decorative picture or anything you "
        "cannot make out.",
        max_length=600,
    )
    long_description: str = Field(
        default="",
        description="A long description (2 to 8 sentences, Markdown) written the same way. Empty when short_alt is.",
        max_length=6000,
    )

    @model_validator(mode="after")
    def _agree(self):
        """diagram_type decides; without it, in_scope does. A circuit is in scope and nothing else is."""
        if self.diagram_type is None:
            self.diagram_type = "circuit" if self.in_scope else "other_diagram"
        self.in_scope = self.diagram_type == "circuit"
        return self


class SlideDetection(BaseModel):
    regions: list[DetectedRegion] = Field(
        description="One entry per separate diagram on the slide. Two drawings that are not wired together are two "
        "entries. Empty if the slide has no diagrams."
    )
