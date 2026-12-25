## The compaction gate reads many PEM headers without a footer in linear time

From each private-key header with a label and no footer, the compaction gate searched the whole rest of the text for one, and for each label of such headers it read all complete blocks again. The time grew with the square of their number. The search now ends at the last footer in the text, and the blocks are sorted by label once. What the gate redacts and refuses is unchanged.
