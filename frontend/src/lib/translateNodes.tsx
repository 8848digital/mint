import { Fragment, ReactNode } from 'react'
import _ from './translate'

/**
 * Translate a message and fill its {0}, {1}, ... placeholders with React nodes.
 *
 * Use this instead of building an HTML string for dangerouslySetInnerHTML:
 * values (for example record names) are rendered as text, so they cannot
 * inject markup.
 *
 * Example: translateNodes("Account {0}", [<strong>{name}</strong>])
 */
export const translateNodes = (message: string, values: ReactNode[] = []): ReactNode[] => {
    const parts = _(message).split(/\{(\d+)\}/)
    return parts.map((part, index) => {
        // Odd indexes hold the placeholder numbers captured by the split
        if (index % 2 === 1) {
            return <Fragment key={index}>{values[Number(part)] ?? `{${part}}`}</Fragment>
        }
        return <Fragment key={index}>{part}</Fragment>
    })
}
