/* Top of the indirect chain: references chain_mid. In the sample archive
 * this record is placed BEFORE chain_mid/chain_leaf to prove that the
 * closure handles backward intra-archive references. */
int chain_mid(void);

int chain_top(void)
{
    return chain_mid() + 100;
}
