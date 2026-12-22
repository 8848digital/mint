/**
 * Safe evaluation of rule amount formulas such as "transaction_amount * 0.18".
 *
 * Only numbers, the variable `transaction_amount`, + - * /, unary minus and
 * brackets are allowed, so a stored formula can never run code.
 * The server uses the same grammar (mint/formula.py).
 */

const MAX_FORMULA_LENGTH = 200
const VARIABLE = 'transaction_amount'
const TOKEN_PATTERN = /\s*(?:(\d+(?:\.\d*)?|\.\d+)|(transaction_amount)|([-+*/()]))/y

export class FormulaError extends Error { }

const tokenize = (formula: string): string[] => {
    const text = (formula ?? '').trim()
    if (!text) throw new FormulaError('Empty formula')
    if (text.length > MAX_FORMULA_LENGTH) throw new FormulaError('Formula is too long')

    const tokens: string[] = []
    TOKEN_PATTERN.lastIndex = 0
    while (TOKEN_PATTERN.lastIndex < text.length) {
        const start = TOKEN_PATTERN.lastIndex
        const match = TOKEN_PATTERN.exec(text)
        if (!match) throw new FormulaError(`Invalid character at position ${start + 1}`)
        tokens.push(match[1] ?? match[2] ?? match[3])
    }
    return tokens
}

/**
 * Evaluate a formula with the given transaction amount.
 * @throws FormulaError when the formula is not valid
 */
export const evaluateFormula = (formula: string, transactionAmount: number): number => {
    const tokens = tokenize(formula)
    let index = 0

    const peek = () => tokens[index]
    const take = () => tokens[index++]

    const parseExpression = (): number => {
        let value = parseTerm()
        while (peek() === '+' || peek() === '-') {
            const operator = take()
            const right = parseTerm()
            value = operator === '+' ? value + right : value - right
        }
        return value
    }

    const parseTerm = (): number => {
        let value = parseFactor()
        while (peek() === '*' || peek() === '/') {
            const operator = take()
            const right = parseFactor()
            if (operator === '*') {
                value *= right
            } else {
                if (right === 0) throw new FormulaError('Division by zero')
                value /= right
            }
        }
        return value
    }

    const parseFactor = (): number => {
        const token = take()
        if (token === '+' || token === '-') {
            const value = parseFactor()
            return token === '+' ? value : -value
        }
        if (token === '(') {
            const value = parseExpression()
            if (take() !== ')') throw new FormulaError('Missing closing bracket')
            return value
        }
        if (token === VARIABLE) return transactionAmount
        if (token !== undefined && !['*', '/', ')'].includes(token)) return Number(token)
        throw new FormulaError(token === undefined ? 'Unexpected end of formula' : 'Unexpected token')
    }

    const value = parseExpression()
    if (index < tokens.length) throw new FormulaError('Unexpected token')
    return value
}
