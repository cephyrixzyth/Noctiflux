// Read dependency specifiers without evaluating the submitted JavaScript.
import fs from 'node:fs';
import {compileFunction} from 'node:vm';
import {init, parse} from './webhook_vendor/module-lexer/lexer.mjs';

const source = fs.readFileSync(0, 'utf8');
await init;
const [imports] = parse(source);
if (process.argv[2] === 'flow') {
    // The Flow body allows top-level return. A lexical declaration in each
    // import's place keeps invalid placements, such as an if body, invalid.
    const declarations = imports.filter(entry => entry.d === -1 && source.startsWith('import', entry.ss));
    if (declarations.length) {
        const parts = [];
        let previous = 0;
        let binding = '__hellfilesImportCheck';
        while (source.includes(binding)) binding += '_';
        for (const [index, entry] of declarations.entries()) {
            parts.push(source.slice(previous, entry.ss), `const ${binding}${index} = 0`);
            previous = entry.se;
        }
        parts.push(source.slice(previous));
        compileFunction(parts.join(''));
    }
}

// The lexer reports UTF-16 locations. Python indexes Unicode code points.
const offsets = new Uint32Array(source.length + 1);
let characters = 0;
for (let offset = 0; offset < source.length;) {
    offsets[offset] = characters++;
    offset += source.codePointAt(offset) > 0xffff ? 2 : 1;
}
offsets[source.length] = characters;

const dependencies = [];
const dynamic = [];
let moduleMetadata = false;
for (const entry of imports) {
    if (entry.d === -1) {
        dependencies.push([entry.n, offsets[entry.s], offsets[entry.e],
                           offsets[entry.ss], offsets[entry.se]]);
    } else if (entry.d >= 0) {
        dynamic.push([entry.n ?? null, offsets[entry.ss]]);
    } else {
        moduleMetadata = true;
    }
}
process.stdout.write(JSON.stringify([dependencies, dynamic, moduleMetadata]));
