"""
Safe evaluation of rule amount formulas such as "transaction_amount * 0.18".

The grammar is deliberately small: numbers, the variable `transaction_amount`,
`+ - * /`, unary minus and parentheses. Anything else is rejected, so a stored
formula can never run code. The frontend uses the same grammar
(frontend/src/lib/formula.ts).
"""

import re

MAX_FORMULA_LENGTH = 200
VARIABLE = "transaction_amount"

TOKEN_PATTERN = re.compile(r"\s*(?:(\d+(?:\.\d*)?|\.\d+)|(transaction_amount)|([-+*/()]))")


class FormulaError(ValueError):
	"""Raised when a formula is not valid."""


def evaluate_formula(formula: str, transaction_amount: float) -> float:
	"""
	Evaluate `formula` with the given transaction amount and return the result.
	Raises FormulaError if the formula is not valid.
	"""
	parser = _Parser(_tokenize(formula), float(transaction_amount))
	value = parser.parse_expression()
	if parser.peek() is not None:
		raise FormulaError("Unexpected token")
	return value


def validate_formula(formula: str):
	"""
	Raise FormulaError unless `formula` is a plain number or a valid formula.
	"""
	evaluate_formula(formula, 1.0)


def _tokenize(formula: str) -> list[str]:
	"""
	Split a formula into tokens. Raises FormulaError on any unknown character.
	"""
	formula = (formula or "").strip()
	if not formula:
		raise FormulaError("Empty formula")
	if len(formula) > MAX_FORMULA_LENGTH:
		raise FormulaError("Formula is too long")

	tokens = []
	position = 0
	while position < len(formula):
		match = TOKEN_PATTERN.match(formula, position)
		if not match:
			if formula[position:].strip() == "":
				break
			raise FormulaError(f"Invalid character at position {position + 1}")
		tokens.append(match.group(1) or match.group(2) or match.group(3))
		position = match.end()
	return tokens


class _Parser:
	"""Recursive descent parser for the formula grammar."""

	def __init__(self, tokens: list[str], transaction_amount: float):
		self.tokens = tokens
		self.index = 0
		self.transaction_amount = transaction_amount

	def peek(self):
		"""Return the next token, or None at the end."""
		return self.tokens[self.index] if self.index < len(self.tokens) else None

	def take(self):
		"""Return the next token and move past it."""
		token = self.peek()
		self.index += 1
		return token

	def parse_expression(self) -> float:
		"""expression := term (('+' | '-') term)*"""
		value = self.parse_term()
		while self.peek() in ("+", "-"):
			operator = self.take()
			right = self.parse_term()
			value = value + right if operator == "+" else value - right
		return value

	def parse_term(self) -> float:
		"""term := factor (('*' | '/') factor)*"""
		value = self.parse_factor()
		while self.peek() in ("*", "/"):
			operator = self.take()
			right = self.parse_factor()
			if operator == "*":
				value *= right
			elif right == 0:
				raise FormulaError("Division by zero")
			else:
				value /= right
		return value

	def parse_factor(self) -> float:
		"""factor := ('+' | '-') factor | number | transaction_amount | '(' expression ')'"""
		token = self.take()
		if token in ("+", "-"):
			value = self.parse_factor()
			return value if token == "+" else -value
		if token == "(":
			value = self.parse_expression()
			if self.take() != ")":
				raise FormulaError("Missing closing bracket")
			return value
		if token == VARIABLE:
			return self.transaction_amount
		if token is not None and token not in ("*", "/", ")"):
			return float(token)
		raise FormulaError("Unexpected end of formula" if token is None else "Unexpected token")
