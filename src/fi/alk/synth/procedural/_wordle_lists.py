"""Bundled public-domain 5-letter English Wordle answer & allowed-guess lists.

Sources (100% public domain / Apache-2.0, zero non-commercial data):
- Bundled ``enable5.txt`` public-domain 5-letter English word list (1,500 words).
- Public-domain Webster's Second International (1934, copyright lapsed) 5-letter headwords
  and standard regular English inflections.
- Upstream FineEnvs ``WORDLE_50_WORDS`` (Apache-2.0).

Compressed with front-coded delta encoding + stdlib ``zlib`` + ``base64.b85encode``.
"""

from __future__ import annotations

import base64
import zlib
from functools import lru_cache

WORDLE_ANSWER_COUNT: int = 2315
WORDLE_ALLOWED_GUESS_COUNT: int = 11500

_ANSWERS_B85: str = (
    "c-mcA;g+*FvU{aqcp(QI@L+7#m`>AAe<c;k%(*}2?0!iw<tmk=s($#VAJ_f}!_v3lp5f|Cb0Gz{l<MLXT$w^&TYt9xC%E$n?"
    "mCWc^!V}OYaeQl-<6EtWLLw~$H_H(a<<S-ehw~%(`~W2vbVm5A-glR?)8elE>;{~_^E55cC(L}A%xsqOrg)SOXZEDFPs~?CH"
    "SdBJQe?{?nt3a3_SThPkr5nOW~iJ<4;1x8PC{<+|RjRLw_`U%?l)-@zW57I`F2$d$?SAwLXVo?#l~_=+CKt2e&WYHC@o1HFT"
    "Rlj{c7cs(oUR(}26-+Q)$qXSXLMr^~_f2R$w^hcxK_*9-60ownds{4j^#zFasy^>O6=e`4xNZNA$*A`kU)3-TE4+~MjfbAxM"
    "C@198Rg#VC^f#-+RXFp5>FX-lz2~RAi{=K0fEDvJZd|xuYaMk1DZ=^hRhi9Ebb~{sw&qHG=@JQECT$Yvpc4rRVImOcb_?VR3"
    "5~uF%V^dH_!s1?M>V9L{hTQ!jVGqD+33#QO=Fq3h&GY5fFuBA8UM}PA_~M^}cqXDKBB2P{Vnkqln1-W|X%HydxbOpB7^k+Y3"
    "pl=?F66nd6Vp2dMy5=^B9q_xm{IQ9^U=^pL=gsEz4}HBu;{E!TigLa@aoC^AuVy55bx4lve5H<gAJXKSE9ImGE7JWzXDB-@$"
    "HP~IB-_n@c*X)opmt&;#-dc%EoNH(FCF5cCVM>Z(Vsl@fsXZ`?>TdAVt6~JiRg%fGbmZur^zNT+D|%=S4`Hn6bAWPKWzND^)"
    "+TpCc0{+%T#IFZ>C@jcx*HWc74Jj-Ejuy>JFQVOWu%V@23#=)@BWo*Fi`2cy?{xED}?8lcNjUA9F`DDZkIX-GR;7xidJz;D^"
    "yh0w0#-;WWblltd{3h^ldrA5c1a6z=g%*&uLBRC~RL3l$m6`@95l`kTtT|zGEi3d>u<c_~i>NuRqdgFqJa-$CnNR?0ipij_t"
    "!6SQ<F<Di*ktaPsI=Z@rg@1+Ng@5BimUSggkA4Sw2-<BRoB)Uo$=wGPI_!c(H8d#8hM({v3=^1uiC*oyg70EgFIg8Lq!XX%W"
    "lVEKHeDS(h+-U)fiZ44gos16@FIq=4Ev|ZS?_;+U%fp)h5axgUrPQ`o))m4Vo`bTSI=GXNgeeB@r=cbTNA7CLhVM?Sfx71V}"
    "v<=Tdj9hBepXBYYXqQ5N|ukj<rH{--gtcQ6krTBQm1227?#l`MYqN&DslS#)WrfNKIy-4|gK?^sxi9D@$M*22NJ=08c!qVZ0"
    "v8fC@bCcE#<7*0n&A+agu0-T*?DS`6JalC$IZm^_&w0^P}EAdf+EMAC%xpf7-@)Qna5_!Gd26i+t-SQox<aTahBzTME%8Tr`"
    "@yZz=RFo8ICG+97*f{egu39sGQSa{bQhC<<jJlC0g_{B9pMuOen-_?}~oI7t`k3vJ;`9zN_NIY5ysR!Pm3PM=_PD*qAB(}0D"
    "De+rkCE7p00|{BXVS--EtGm+GoeFNh+=1q|Xdn;u1tXD$_6RTn$`=hnx)~QS=%R$f(LJH_-I#pqrZ@t)VEDw=M*8O(S{K2`-"
    "3mnn_$l<Daf0!MdchPBdnhZ;I=T%K?MB>oNB3qwN(d+XK5QPz$!C<^*b8F(-{}()F|iF?7@N!vHIfcyZygAiVx)=yLr}#yLI"
    "kJVrSO3@biaH_LWzTkV?-Cw<y;8&@$yen9F#SZ>rr@~KL#2L8UQj8^cFNk;SYodS}eQmtOhTd1nQJZjFdwikg_iFnjxVClY6"
    "ygxD^X=Zl<nsN+Q1Ij^&~-2o**iBK4butlx&!1$L(BBG2Tm{|FbZ??3$m*+LwAnACGDurBZpAm4Ub7fhmhm=@tjmI`Mh7HJK"
    "DL}}q$$T`*A*@B~~cV}!+6-Wvpm8YYhV-HYKN*Dwn2KmE19<zVFs5lqzaNy?Xr;RZ}6OP-qG_t&VuXrL<qxwMQw!@iLlo$NE"
    "P;XB*8y;bgGsB6vpt%%xNa#0ExbTLbF*DM0GA~&dV1o}TTj&a%TMAom?Fv*KQV8Qlwl6&8B$=irkpB{sL1NoU#>Z~#ho|&jv"
    "Y*~d`Ji~<3uL+YOu9V39r?UHMR$6*q92dj(s+JFWqTIf7aY-D`*A%MdNjIN_#^=)o0{+F<VrQ(=<E*a=uI$4Ohz8@-F^rmV7"
    "bdWk(?HP`&10JGIDBLOSX<J21(f$_G)3PY<POd{g@nUKNvBl?lfydI(ttbnGM&K8(<GmdsY#S*yfsQK~wri90iHFo4~{_me$"
    "RwlrBX-!o<&<5fBMDD^KCq1x_V!jMO#rzxyc<+!YW$Dg<y~)<6fHp+lcukAFOyD2P(|?nWU4a$cY;)V;yvR^9kKZXoC8VO@a"
    "U$Ljapy9!3W{Mv=5f5Kj@5%O*)k*?O;q)G33(x;0rQ)^WIovF$GfhG>L!b&~JRYgSJnUY-t0H`w)0f)Jr+d%6X7)JqI9vVu%"
    "%0@F2`Bp>4fG;UMH0l?nsz0mQt)jLf10^FJKN4AefDLG}v2;qeE*ZlkYS0p0?hFT$VV{Tyv@QKsCb|zc>=ADHf;T{pQU@zy!"
    "cs+kz#^bqA;p^?{ksn~UlkZQH5<iFG%I8N4_I8)z$ioHXN?rIAEcgr^utIs!ml{JiD)M=jIjH!sv@Qn?Hy=_WEl9>q~VQpLh"
    "7MA2U#J^i{1iv$K=w?Mu_Ig*dqg-Nq1kaUS*q2(g|!FT&0dxE+4`FhN**8c?~#hm&|}f&C`cd=#COS6awEDGNi1ooN|1@6tI"
    "<syS`N4pBQAnm|iy1wjXrK{UR{5>yiBw0jeJx#hPYS_apb+fyqf{DVPogbUUw;Gld<a496@)in@80bwVJM0CQF_!X<Irmj`S"
    "bxa5fhcH?+*pw0Lt^nXHgg4%I(!rjvp@}N+<EzG{lvE&Xg^qRiU4LzF8aH$y}(YzO00Xl7;vNbfXB6Ao~r_lXjuzl=kA##x{"
    "U2Yl`Wo8>eao9YDPQn?7;XWh*+v<PZ1BPKlnJ!w75WZI+<*LI-=am(@F$0+j+6fp<^5Mh4vR<E~*Smi795#bg@gmnOtx%<k&"
    "C;Kc4=!!KZk$hpasGGOxU<k<H1~^||NVLDf8c1?J_87+Sg*NIj@p%WPan@gwtDSKKswUu`wQ-xlL+o{zf4e#%~-pd%b)u8ar"
    "Y+wP3jcPT8`o0`BM{rg@mwO%V!5eX}Jdz30vxaFYO?J#f_YLIk2sa6z8HH;z@?ECSo7}Fr3}j<|L>zFA6OS1d|*H^xh_;AZv"
    ">n7tTSC>YvZ(KI|GJ5^4OZW&^Ra!!~pSJ(j9#M7L{)fpqW%`@envU0TF)Pn`r25kk)RD@MbJ4&BT^Io^LJ2Q)RB6U~9V1$Db"
    "o^Gs#S$1Pc`JvVGJeQkJC-DvmwGuvXrCRxKmPy|p=n4Sn2U9c-CNoDU)`d>-iY&!c@Zr#fIAF+VUwNG<TQVx9YN(-PoF{znL"
    "!|jr*(^YIn7mXas$7jm~C1L_4^R}?Mwcem50bqM_64>x_+mI;P;yud2<M1F1^MPz)<$JgnJht)4W@rj@N$#;B>`N0?pS``6="
    "N5EMhcS(<%UNyHcnE*@x(9q2F=7_BA}gpuw-sz;)uO6rtqimXa6_pTNni=iCrVwFk+E{;keTox%O&wT?~Nky#D+*o1Is8-@6"
    "juXb1<SG-f-k>by(ibU_rbgupbqR{kPcC3cp%|7@N80&4Mj4J{yenp6NIPCfj9U&^9XcxPDSkFYI0GTw(ei5P5PnCOI_o773"
    "EAJGh?;9Kp2>xp!vgy=WLN*};IToX=qv>4*}L9Zr>?YQiAQn#769dzQ7<WA<veOS%|#el-dG!CI~y6E#q2)n=n?<zTk*KI?a"
    "*7xSPsW)62o!f<c5;Dl7I5Y{^zSs?vV*mm7ZmCs6rcir#Z#rtq4AXInQPHxyqKBOKkf_b<+9SJ^|?-N-K=B!aE{#>3P7~64n"
    "RpQ>4()4<v33n!*8)*{)@(-iP+}yV1-W*CAKVF(eBrx`S^3W>k9syZF!hE|g!?mUf-gtaUPCI%}ZJW^W`TTQ^uyC*162}(IN"
    "l9A+9;DQs%@%edrWwt2vM`ymI1i4`uHBWHrBi%x{e&vC{wLVw8!Y#eX+X#IpH;CStP_ah`|;Uu81d^27f3zA<jWlYzqOo}Vn"
    "5#jSP}HL)D@|G-tfW9I&2ouX{)y%GSq}0yzTD|3^z`CpulsHMNYLQUcK2C4<B7AV0PoqjuRx8D)817z3}$;>(|eAZ27lY?^c"
    "Bja#(2Ja?C_sDO{Sd&$}xZj9KUYXr5M_dsnXT<$uUAFl7Jr6iM94@hs1<Krn<H3L}}Ww0pOAd!X;MjTVfDO&0ZDi(a=3gzf0"
    "_VZ%P2kt^Tn%H;v{*&aCta*1iH`6GO$PuR!B3#mW%KwP;p-NFZN@Ppy?X~#MVc1i)6*{0tb-hFwJZ8o&#bJ$J&;L0RjwB*Ka"
    "TsLD>px)f-evhrT1uB!jS1elCd;D_uf1Czvnh^kb^I{fY8>*J|TGQL=Z8VTgniCkFZ7^>NH71_4^prZHtQ0n`>BT)Fl3RI9i"
    "n+MDH+1{({cGK*pBikmhz4q|!}eO;`Lv-wrSPx1x{5)m!Iiwx|Jpi?I{3Fe&eSUW_n1gTutpQbo_}kJD$&M29>vt{2TXkRWG"
    "0_s*=GKU3BDY(#{@opJcTZ)>U<}QE-zrqQv!pl!CW@&HdWrC@H!lY;t1Hx5%%j!Ut<B2bl`-a$WaN^oK|mY3WrT+1Xrp*kR)"
    "5ly*(Yv>oYkYoY}cR;`JF&rBV6*t-#!Yq?^;5i>M^<mC#yrpIRU3FOiBBK9cC9?r^w%nLZv=2*5;KxZ9m5Z<&9N3TblRHHj?"
    "->pc*2vr#q-Mx6EjY$=n>EkVe%`{P1JTXYfvb%u+^S&*>*Il&}Q)5nFLY}zwoW=qJ_$tB-`=N^B73x3YlP_XI$0A+8l>i"
)

_EXTRA_ALLOWED_B85: str = (
    "c-mcEX_}<C4!lycT*xF&aI=`lQd#8bUqr|Tdj8DUQ<Vu`WGNI1x&Ame`nF!H5Q@gVT=jm}d$kSKkFUPIY}{7y*JbO*dM~}3@"
    "X>ZFLmR3wmV;YMeZAhQ_$jA8mb2f>*q&8CRbi|qSH-zn+j8}L6{dPFx3HJT?5fpO-*5SGO?hrp@pAala^R<RC|~g`Jsz<(Ws"
    "isBZGJ5Wzt-pVvU4jZk3qlizO{_6p$c;~wtU~Z;bj`oT%BXNry1}A_{p&qty}hL57o!lGauBtt^T#oj2=^LD?ims#Sd-eJN%"
    "X*&gEa%m7_Z=%x-cs9#;S2)xTwIeD#^D-;=AgxLB@Xsp3){9<zL5A+c)b?#i!U3*QBfO@n#WzWfQUc)OR!tnpf`q}#cQ(M{D"
    "ca>dHsw?*g14fCo)eO3!TyH(p#?RuYYF}JOnH%_|4daP%4tYz=8WE+O>@JM`O$HL8i#N5l+`KpiAtaq-iug5B_XmD7KIF*~5"
    "$|J2=z2Ti(U++cl-BO0R#cbl-;X`wIjAJ$L+{dlQK8{6bwOM}Lu5B8zS~8zG2Cn9crPGJ@S8sOp!IQqDFaEl}*t$^tI1GO+1"
    "~=llSe7PmhC{#vu)co4Ykf7h#pqgBO_)ijHT%ZRwFd3=VobFSQx!)n?7%0ycP`V?mv0SiFFWTkdF(^Wd9T$mmBDeL`8muv!U"
    "QnlLECk<^~g!lpr&haWKV6~VQidAY`I*VUe%pd;B)b`Wvf0LM$S)capRV92WX8LCYRB1qki1VL4Vv?Ob&18oGcon>FQ7|F3-"
    "{SB*0KO-xUYN^F`x<VPjTUyE4F{T3^Qsc7x@KS|C`A3>T+m##X<|ICz*leuLwFtT^sA#%hEKjn(;EZXSmRA3t!oFpe+nbt}&"
    "?7PD*gaITfZX1;Jf+UzL&+?HKjd1|}9N~X(|+B^=?j0MFGajG*s3SVyfL5q)gM(gP|Mvw1IC*}lG<FodA(ZfcY!vl`>EEXQ0"
    "&~kOS(VPvoaZbyNZJe+<u8cU5E8el=i0TZl81i;Kkei~Z7prSr1uxj<RSR^1<qNOxJ&sZ98(QhX*I}?2)PNm=G2tAI9C;k;x"
    "lTKwvFKA+hPao1kJ;=ArX>G`X@?ODkqwt~!x-hxS~Htjr*x~2DtN5JJ!WoR_HZM<su}dIJn$=Q?V{uJqj8mAtjIAJIJFK_!R"
    "iDVFJ4cF!K3nmr!`A}Yxnf)w%nhJ?hFSyF4&%-8f1uzYz|-AT&Nza=<EPgf#(`lI>B6Au{)fBp8y{T-w?|Hr!czvteQV<`4-"
    "vasEvoO<HInX73R9&*?I|%D?LE@33GWaXK^%IPwWpSfkVxKX*j*+GUAZ)TU89^6ejb&qaE3r9tm!sPS2icnUmHOzn<)jZ{=^"
    "8iyzkqZsUd^NPkPar=el1;7qqzAd&@onGrrx{<Y<qYH)yBI~RVyi}-+Qk67)UtAw@Y0UxSQFrS%S2^L}<ir?UP7WlZ`^8;L~"
    "GKRJ|{kY%<c-;Yq%vU0?ef2mG`{}Fq$!U-LV%>A;aaziA@_!mwI2WTiFE18x_;`$6gz4iX&*?Yi8&836>TI`YWjIu;hi!9_&"
    "nnW(9J2FKVJN<;b*^?8Ed2$Jy9M-tN4@g4GXZ;y**fz~*=Ghb>fyvM@lTjQjIh3qCmpl<x*SLxA}WT77q<=uq^H!^Tsp_+bh"
    "Vy@0qy+V>5~6lF%iV;_WBCq!n^9YLiCCDEx8>|E^zQzfF47rPLH#vxV@R{-6EETFNbLYG3dPmPb3!Xzy{1wZXI^|(YsF`MOg"
    "Vz9{>Y+<qN<Ko3*o9&o;Jo!vEs=z09`Wfi@aC6gywB!-;sgMaOr?j<q(O*-k8A7J?T(1gmHmy?_+VBxZAJz1{)yd}D|7u+GT"
    "~+hd6FVuO=_=g^TY*g8d(j@GJ(@3gsec^!7QuZD;ng}2p%+l06f!(bM8&E(Rtq{I6~%)~Y}m>C9zO}w`czwTrPe=$_gJ)jS_"
    "P5ed#SVF8FQ}py_2Bj?8!YAX@ZUzE2!ZSq33IAD6j(6uSb#+F9wtHv!<7v}?Y9AiQuKa#sPDSq+O*PLSR|EvRGI^Qwz8-NPJ"
    "4lXs4RCCVL2sH!n-2{AvHX5K2w%&wiI_-2J_#kf7^j{53~>~KVqQLez>ERVIMS5MIKkC;+SNiU0IKE+o+%nI90RU-*(|J8_y"
    "hrLzuy@29?blJn}Az`CGLb$+JcpbA<zfH``}G8u~FK9>I>%$UzY%9n+6ncn($ND?fxa4r{9XLkP{5E`rt))GtFv7aBlQ8_-$"
    "WAx9ZtD%=(r0CDI3tJly{BO{d(ac@ARNK#bmHutz7vRTPvtJnavz70U(J3Lt~W5BWh843z(9<6|+#&5UeUNGGyu?APT?5T(h"
    "&B4?rP2$zY)=3zB2F$g0tUDBG%O3%yH;I~LCY%}qcp8k0Dw$uD<{guhu=Ew)Yq#rm3R(9~f;T^!3h_@TwL4WfD3;V!wcg-6v"
    "s{F-yz^0xwO28Oo8(7A#2b#fJ(qCRD()?mubLiNkpIChaSd_qE-I?K4gh1G8`e8rVLctv5HFg5@fZyUt#Q)gBE&2N|<4!FTV"
    "GQRc!h(i`h%|bB4yfkfV(^5Tozc3!#lbX38RvLMr}70X)*o;$#9kR<A}rAaY)S}6Kos2S5%>h(>$n-r9^iM<Zo&%)Wob{7x5"
    "<ZVh*yw6c2dU_>C72voLDnX2Ae+bW-cqw@y6xaI8f{rlQXRBcF5JF1IHalqITkOa4lzX#v|o_IGr;g(w~=elS|195*qtfg!h"
    "HxeIeOqc-0AD4EWgG><}MBARh7h{YI+r1@tk80*4*G@H+Je=)!Wt_C}tZa+wnTUxwOfVF%ehApdlQ{%VN^m}YvID_R1k(HVL"
    "9PkjP#q=7qfzqW1(RxVtga>eosNZSceG>EQl>Pb<Eb1<)sGat2#$y28!@lbq7Y5fwpqd$UccP`+SG-*Bq&Ow|DWQ-WdwQNk0"
    "0@D?rradZX^F1?NDGyX!N6a8UwEW)@;8>M+5)}y7Y#JyBCz#0pMVx4rS2A8XBIA*VW!e}!7R7}@gWQEZ`MVDwAPvpiv7)0zo"
    "`VrBOr$zOjh~ZVlWD`t;1OfpX!wYq(cpon@$88?DrU43o|6P|49H9z$Al>CYm*3xg+XQqB3Nu7n=C#6th`<QmYt0CBnXTLo;"
    "XVkDZaqsjWETw5|UkU@KUaExN;1HWxp_z{W><~ig38SE-#B<wclwu5YZJje@=xSx{|3;cAge3rttAY`1Kh`$-rb%^cnK}%OI"
    "*sjz-^PfP~kb_%TMZosW%gtkKSISR8|09BE|u%siAQJSGCt99oB{1P`{;%3-Ms#?sj40X{d$Bf%tSOH2q~I6YkGxMkNwhi~p"
    "qnaC=F0B{*A7`j>cxWL_(4`WV*uKXj1q*;jf=?b-EItLjf7)3BJDu~*F+g5H(V?6CSQ&T52yU64hmkv)zAr-bOghU5T-*V9W"
    "y>ia!Lg$RUu+zcY!ww$eQBSn<>t7n&?jFRB0+>P_Q944Idoj1qz^127Z;2lPFxUxMev*%==^KTXvC_Y8gf-4|zY#Ar@QlGDx"
    "OK{Or!Cpe$yj6&Z4x`i5KM!abapsV7$cp*OTRc3+EWC>@lpB)oDy4`9dnPR`j}h8^NyECIP><ImESp+9T_M$sHqdH2Q=QM*k"
    "#W7v^0&T3_rWruAWtMTp<F}!Ya<EH*&%fEkvxf5m;=q@AWmqlVA-!=g-NN=PC!U;l_WE9&HK1=U9r<VW>F4IIeW@E8{y3@`A"
    "{@V!!t||7l&*xH`w&WSgy9E>CMQH=%lLXRsWYVGn^Fn80|lz?6GU<Ap7YbNa_!Bi=I@xA|?1c4J78R=DX^^H?`|)+sAPlDb;"
    "*yb0R&ii0x(|0&RvVH8sPqoKk5Fx_N0{G|OLibJx5Jk0VhOTFNP$Hbr#o2Fwv8%6a}-m=J{0@$8P1jn+)iT7<fRYd)6C+>>f"
    "4g3!xQKn39LEjCjNI47^hTN5{k}i;koZQXB@+cwxlOWqOCg9H};gm9RsqmWE^OWAsBQcjNt>RaZjcJ<kLo56eTm^jJj}uY<!"
    "LAtPjVRVM+&~Yv9h)G!Az0=>PVOYJ>t6Jw|H*>5DdL#3!6z7wC`C9{om1(_gJfUW@0J9$(Ng@F*cgtU4jS`KmeXlIbZmkkQ7"
    "I3da59l(k~9ORDNYQSIbcjM*_*HkX%QZjUmTtt+ddb6-4C*l%bSlZMBFpz;5D}0=)8mxExUllce@}UVzABQ;klK+t=h%LJ+@"
    "@oF{$5+>0+|t1fWDWM>y({CuoutEf3NiTMLhJ1)RTLDHeaRJ&90G{ED;mu`3}iE!pQdo6Mh+fc>w`4<8;>5wwdiaFW#%xu~5"
    "*hFuV0wqnR)TQYZoC3x11Tx2LCoVb=>=YV^@kqsZX-UlI&w~+G7#Dv?r_XPQ&Os<Bk9g`Su3AMRQT1%Q!*}L5s<9>z@)j|-{"
    "Gf7KGc{&vfUnFquoLbBQb}^0@r!9=YRUPYG>#;;k3=fSJVJyIbt^_E1f$)Q5Qd6FNalX6_EzGv}BI*8k*TIF($tG8Evx>6BJ"
    "2N++Xd1s3FJz>3eq$M!Nd|>Bd0#BeShPe|UgZZnE%YAyrjWB2p3I-DzIcnNE;?B$o*e|qkjzi`pTGXK7lZ2^a21aG+@=%Ta{"
    "sZJIK^0=DOe4J{B35V?Tu3|V=&WR{-K*^qsYr+CkAI30pprTNo7LngLNe>j*XgIx*_q~a96-qj?V*}n#$L)*j6K%0nX_Bq-}"
    "<WDgPqZkMOkk)JpQWVPJ&A-fn+`Z)m+}3M(m13<lr&o>LKRAGR>FCa_~18=l-Vm~%>ee|e0t0Jv}K1*Si4Wdrz{>~47+dS)<"
    "&z?u1xc)G~ql)G_b;N^;qymKGs+bGhSF{-{0IF7B@dvWkw?>6NTJNEuit)n;=#N{oH1st<CW|^7ZS$tZvIsEgt4FoeJSrZTZ"
    "%Nf=5hbqx<p<uWNo_9w0ft7~^9_P>7H5lvba#PhHKat#BCROm7^N#Own^?NZV*Es$a|d^#%IvmP!6CMKW$#Jgip^{J6AZAoY"
    "}(jdIi)R~4h?6dKm9n-0b<SJE_Tv|Kg{Xo^9s|Wv6kXjyeJ~fDs7y?uzdi(3$rl+Lh$5d&O64ufI8AZ2U0p^e7~6hiOn(ZC>"
    "BU#yli2WSM_aTahb*kaaTNBG{TD%^aRFfTxnfd9z9dVk?1EQsFMc6{~uk%|0nEH?>8USr^Ne$QXDT5d5eI8=uGz*?~UwBL4e"
    "zH(GTNkB&Y4xFZ|J8KeBYn>}VC&ZTW$4%$W(H*_<|O{T$B4`dI??Q8}JT<*ZP#4NAO#rs4Brn;y0G#$P`ZE>a|P&CEyFY9+?"
    "vmubi;35!n5S_T?UCF?fxB3w~~g6`)1R06}YADej*Zhd<`!m_svjW`r0Gq;D*h)n_ot<{q0A(aMBF+{OGuWXi{kn1FZ4;Bpv"
    "<Bj>bR{01Bcf0-e$Gc=Gzn<|`g*=2rv8e*-;ypfdb<R0OQD&>+TVO$OY7^y+`IxbK!Coe&UtfRA7$;j{J!xcag%u^QidP;Nv"
    "H>oB9myPNaYmYr*GUy&T8?|qBRJ&@6KfPQ^dZ1t#GF|WO?5N4FOK4r#ra%m!_Q%8`CxzCpU&L~%VP(xDq-ivk6&LVQENw+<%"
    "6xtky4y7GYBgW#HE~`$cku%v42Wu=bei`p4l&{Mw;H&U7(7GO1sSC#7)-ddJ`#lW)}pRJz-hOE-axujgY$Y3pxbjfiabFr)%"
    "3bTapWLW%4qo8Wb9knQ~XAfrmCY7_T8_KSnZLIaOxo=)trv3>_0;N>q`2&RBQJ1(lbw`GxfkQj_K=Ne@!o!qA6jF)AP$Ha=}"
    "61uj^@jXWMF*k=wN@fq1RvVw0=42887A#LVpS&@xcUM<rcbh!?etkWg-&*!mQT%`Y6QglUPE2lfBr~vRr7dE<tF@6-A82Lu0"
    "l)FvHISiutYz;X_7OGg703d0&_qMBpmSr|6z-UAd58xowN`9NC**pHwa>`@3{C>DqFQk=fti{p;zN{mTEWFdMqFKY&`J64c7"
    "dZnj<M%sDR)%0BN~QfsR7G5bO>9khBQMpmz{|aQpIKHxzFd5?tTkoA39Z`k(<dGYKLG$tatcqMPj$`7dLWD(?kEvsG!~m5YZ"
    "y`cC7bjt=Xe%s#eUO!2CMw(n~AYs6fq2Bi_^!V?)G5X;G$HZ{wjNWi|2!zO4#YR9P6alOQW%sC!vs}7m<+5ge5WYQjQ0?X(E"
    "nGc!bv~4oKFv?AXeHueYjE{v}JI+W%T_k9r$x;=i;!c!KHjPugp%547Pb4tS*zkNA*(Jf2B3vGu1V78%nR)fFt96(3Lj>a+y"
    "HYWtJ7^C0NGc#<9C%>q%I_6ON`*hM`I#Az3c`WK*GB!BYWK(0YxfoH)hW&9hOa)5PTe1Qxw`z^C8oj0q<j(3a;LTD<rbE#+L"
    "Q@Lam-a2wlQBR@XN{wrH2!;?Sn#;#aBcg&B3$pa3gYl1cz*#L(wra3%5{YB^stqT;E=C`F%-@~fz~Cri2Bs|PMhqg^ODkmo8"
    "3G))ERp;N7Lu=WN7eP0E{&v<;)>7Z>G4Ly3NPduX%s05SC$Jbw<Pvk<eV*$$wX+fUeN7(qg-G|z4nt_;jd_PuJ=h+MW`WLG)"
    "u@vEW9L};&x0|Qa0m3ul`xbo3+3X``j|d_S<ceeIf!<!POGu=B};@9tmWnA6<1dKnB+N@W8>-)#kNhTy|DPF>q~=Rg_-5{b#"
    "38NhJ!t{od+aH=UEmm)`7Rpas7Sgl~I77h^)Sk8+xo4%eV^VzL;L?Vs!8@IqTGao*rgC=w~3yk;LCG{cqf=$H)WRV=iSI#)|"
    "iuK?&WY!CU!U7R09)34?Q&kKV0QI0uLH%J&<agsOS@^zMVPkzROMFVgVs-6Q~-7gZs`A=|D6N)D8u6VguEc=-BjN#>2eKG~>"
    "Ow|YVxa3RvG5{0qsltT=Dxzd%iE4FIF~r#wqj%<GL`;eYIcT)lSQ(u;u)dgF7gdimVV)_J5C|~nPZg*`Nk_oWA|n6R2ZYGKv"
    "j3Fi$BwEX2H;yvr1*sd%QFM^_|%(EW7z5vPUOQVc#2l5oV67qOg|~P-pgp`Y;DT*Xs9Ok^tn40W>itsOHT=pIG3NW7qJz;o="
    "6(tI0iu`W}f0L%{&fKWqH7j?Lp1P{UT-Yl8_aGzJN8F_I6Ssr-!Tm0Z=c#IACNunBD*R3pef(U}G9%I1gJTqL}_$)Z;<koJF"
    "8TrB@grQ7t~PAN<{7dQA&GjQto1Op78v?EjCa%C5l>;ST33A%>Ic0pdp2loOvu&xJ>PNvN#JFpJ*%5zuZlXcw^uIPSe`?JI!"
    "(f5jEd3}z~a0?zDfB#&A|pjMhqi$^fy8ZgHZ2LNV=_jo~Qcz9&DDJmvcFDm#$;~6b#NWRz50sfZnJy>>PLfn^EnR;RN6bb$5"
    "ZB#8f(_SuO8pb*o9^rIjdLiNuAy9CC2G@9_>)*(&zKlSWWgcbt1Zf-x|KxG0>%vCFOD8nI?|K0mD_!*l>=qXon2`KR`^L}*7"
    "ZrJ;VBwpNM713x-Y*#tmA(j>UrE03>5pjx73Qz(ma;KNe?n<iNa(r@yCnrZknLiwN1UtC8;jK4?wxT?HOI?c?JNj$(*=X=13"
    "I;%(r%u_A1u%b6T;>PS|!t`P1N+@c$Uf^x3d5+R6`&i+TbkQ6|U1;3jp$mIVV)qeOkuNu+`rPtc<|ifZz-LJ!VJ%wJKZtkiu"
    "^+5v!MNpE#{!RN)r>h06DV8A*l2B)Bh<<}z-JR7N=TD=QUW5(pIRQjR<z6~aj%PNK^oG@@p86s)v(hP<~qs3_E-Jm3njw+pT"
    "KW#v3}D^Qa&mdBS`K2;*&LSU$@`>P&%zzc^|_6OK=5^2rEO4K|%nz*A0R^J2rIhF&RV9=5ccz?kAgP7nA*o^`R{CXlC$b@h&"
    "PAvT;*!VL#$33uASe&Aj9_U72mZd8t+^8`%;nb$41|2VL(aeHLFf4&%Y4W1Pl?^vjHI7!H5!?PGMARq1N+$U~!u<BpE6@d@{"
    "^`o~sx6pE?Uvmrt4NBcRSA`98m7s+a?x2tJuO7V?SmR&CuZ5H%9EL~j1^~TuYO14lCa<3OQ9#UXmBu5T}iU^bDFI@xKLu5QG"
    "FG|nLoN+#3*I=^4k58E1tbG)eIF+f{QmwyY+UxbfV-Uuuoe6WSF18hVgx&+65~!u>hfbaW+NVCrcKQBmV~K5hWE#6y$T~SA*"
    "7JPaegplvUD@iN8C9ci&f;iS<gJ4Xc&Tci)Dovae#OCB#Qg?oZS2n}9Q#__cFMi3=NMsT!UHXJ9ZjL!HzIcPmc9e2-Gz=#xm"
    "{Nw@T-@I8~{KT!js(k1;uf?JG^pdd=UA<b`ZS$bB*TixX)A85%4kpgkhldEMWnd4RWU=XVqsCPDYW`i5aC=o}5<?SsK|BMWj"
    "2qw9OGIcu#^#yU0&@$JxqqtIWPFAqo|Lt^mC27ZDFq%>HNIgJeFC~~zF;{iD@k~ZizmhOs)^QOO?33_UeF+F5E8^!|OZzup?"
    "kt;KZeu=-5xhpIBP>TgoH^-;#x?_{o`gg%fLwwSV&G{Jul?`Nn?Wei7rx!yp9%1ZJ4U_3E7cHS*$;Nz`UT!Zck!yaU(2fQ3n"
    "q7T|5|gC^vou_v8fCU{Z<T&`MX2Pl+P^E6zyp2Tk2TR=?=y~2a~HX@GC)#FVoRvX}Ia?7k4~4NZ~2xD;@WnttK<-EPGZ_I1Z"
    "QgR>5I2ft(2sb7_2c!Dg^Y3Z$+&Y7j+4uyRG@HMi>Axm9xP%V<3FZlq}6+t`jBdB+-3cD<Q?-nx4NQxtDR5UI-1+eyP3PXE{"
    "pn-0iy<;+#<mUC882=yQ<dRUpTVO(eouFdMcDNBf?noW{>qQYGiZaOd8?p4i6$EM;~F4IIf%J``^wbETpBGp~2*=0_T^?%gB"
    "?()pT6S+&Ly*TTp+Mc#U$de9`zg54R!68wdlBh{x#ooK8A(M64+GOZmw8K=Ni7rvY6S)@&eNz!?_R~K)2G0)7e5kH6Q!lu!u"
    "AbGT<0;4s06B~3_ZralyxI(}vf1Rb?O$6n)>#xClX9xRrERm349*l?*>#NWjvK4{r(Z+T6?G)0(_@q(GM(&DtQbHw*~%S0Fy"
    "4`zsuA=z*QuSd@S}6!CDHQYK9|++#X<1&x?BDL5UJyD6PK%~E0?Lh7rMS{A(iL=M2!*%-gw7lrSYXl$S}N9^{GDpahN!)oN="
    "4T5N+#^_|472)oPZ;_RxQoO{s(_8L=BjNeGw^8TYr6iC`IU#KZs0u5m+kD<5KWRVi2hm=#MmEWo%nv6@>h^}?x6z}T1i$b$V"
    "zg7kQ79ZCIXIEYca@NL{u@euPM)?gkML7oyppIQ@-X{eafKH4hk4*{BGxHNjNvPG%~-zcuUixWJ~sS|^{|4m4z(y?9>l4Mun"
    "wp-vvVimua^6V$qweCvl1I8^jOqTwBvb^Zb>f@BrV#j`2w1i76Iu|6>4RA!evr#@;NLW^U99i+%s;+o=7h$wDH*n<*TNTd+c"
    "O;%?N|fsbKq%Te)IcaXop`~`2d>5Oq|w^cJZe2K$Zn9<120ei5l3lww{tk2(wz8FgN0GI0~1vG@a@?g%h<eGAH{<i+|5;1r>"
    "kMagMp;{*wh=%lOsk|m2E?+yA>jPJ0kF2KYmh^;YF=7IXkQX8k|@c9wfqhCD%#)4a25Y&n%R%4=FDSIqqPEb=$~HUKHmPxI)"
    "{X=&&H%nA?R;&tbo$WcOD?DJ52ocVwN(j(7@z<aA7RL#{~g^G-pH4VBEukLIKvNcpu0JN0r?FBYf5v!*+TIm?0GjtY?3npZp"
    "TTT^cQWG-;RsM2XHdUjvp2L+<{nuboj%-|Mgpj|OaC<H7l{*yXBJV|vdCG(NmDpyR+rH10~ket8%k;2U;TPXvnMYfJQm8(e7"
    "k=)zLb2^L2W{r{VgL+%wzE&ObOONp;?)1g_xuvOI@ujmkZYtYXkUCA<(J48sU!?y655;(q)w@c^Vj{FJYuHj_voXDWEH*uAB"
    "sKIB-RZS#m`9wwZK<u_?x>M~xyRY4os~5!pDUr%HwGs%Z*GD5dY=s=>0Vedh?#=vq~u*G#-sQLzRz1Lk;!}{7>(Gk19p?OKz"
    "c{!l9_?v;IoqihVbh!)+T;f`#3Qq7M>;;K@hV@kx=pVv-`6+cYMkQ4}Q6%?T(j7z#786>ZzDx_mu8ZVljo>=eY{4k9q`8kV|"
    "@BXAK8N*Dc}dxRnetxBAK51@jQIp%TVP&Q{Tc{e4DBECj;mn&jv)bqwAeC8844o^u*-VTo%@)u&je`V$M&WN4x>3<QLGCi!L"
    "qnd2>0KTHLG{00-cB}w`NKcA67sPlKn>a`}Op*d5}_{;!1+>J}-b8#&Eg|A~u6;~CoF8Oe$x}kh)YGzN2%$!6un>7KrOjSy)"
    "!6Ta#+0x?2yXbBiXnR}@kOtt_RHfU@5UN}HWMl`{p&vDKfup^6A2Yc^atc^Z%mkknJSTIn^!LSFyv~BJQvhUA8zuXHQW}1<6"
    "+=SC%<o5*3v!k*xAjBz6>rco62gv3z*HPiVJysd=9Y>aQ(~xY!+R);EnS<lNC|G2y;)B%BN|PuOz9ZUr`Z;k>#Xkn7Ivqd*V"
    "=6f9~s#zA3c&hl{AH#%+A_ZHtVl2sYa`wAoV8G#HF{IrKJmGcGgs3mllF8ErSsy>?zvIgX#vQg{A-^3-YM&320c0${oyq#dM"
    "XO{@areWXG#X@Dd4lW+8tn`NgEzZv3;#r|e*Hsax{y<2|hr`>#t4R_@Mg=OlK%kk4WTip0LzTG|QDj1u$TOm3bJ;!J>3zT?3"
    "ANAmQm&MA)QL7G;rK(n*7%Nnm{uHElx45*r3Q?p{dSeGg}%gK&dwEi1Q=O(oPkfpRyMCvVxS;;qUzSw$f{zp??vy$a}^#CLf"
    "ZU3vj<(R`ix^vp)c0qG4R7m9&&x*!fxlSv|e9Br@4V&**)}b@CyWAQ7Flsn}l;{Y(uig@<tR+d{u)wIjpx$(*o>|EgRIW5Vm"
    ">H2&_1mBS`BjndEup|DUSXx=X=7UljFioVpMk8k^lo~9dMl~FVHxq1o#Xo>)5h6aR+m`oIv^N*%`(r<dg-h-qd(YM_G-92t0"
    "(GK%Ss2yl<q3v{PG9yw}I%)8F%O7T8?=u{{o^7k2<C9!Px#)MJpls)g2s0erE=>eI~QUG}S2=PUU%leKrI5yK^BAWx3f-H6c"
    "?Ci@haH9dkR>eSyH1)MVGy0X))K+;O#|u*A~1MlHiCWORn9TXvN!RB5XtTlWXNl%l4v0)tV#_Bkbf4-Z%@Lb6_a@=gJdf1P&"
    "!(EGeYplLzhww5YSaM8w#P^C|G5+kW{!aM?q4NvG)l>l_g7csF)?x<5@FUv1M+{{DRC8F!pl^C1!;-5M9O?6h3<`oE%aO{A4"
    "9cTT)n6c;|&Wk$r_{koWJynbD21pGtQ%*qm@>PxUS)HQclXBJvckaxur&Mm5<-Pr!l!^59gzdbFV``8zHp09?`aiYI&~&f9J"
    "~Q1~>3Ep0vJK2sI)%HxBZ=+ChZI9Z{Uf3p=6W{mUWPfilxt<=lj;szrdNmaLBOYPe$QNMF{K6DfntK?=E<8(@vs_NzIOKytF"
    "C?yngcm>T`DoFEqP1_WO!TzlRA^*U4dX59swC9baxUf9RAnv+;!S4r^?A#ZeDQKgr4I@r)2eb+_Z2eVWH5Nc!jj(q}N%pmg`"
    "}4X)nLWM0p8|wJ9ZG@|%P06Yh0c(_g-oK0o1ISDTNy=Gt7zf!!}a{9-MD7jj9WA7`ZrD;wV3mV*J{{XaeE^=w_}yf~mZVS4K"
    "0HC!%u_-AwXE}GDkoGLG36ZIIcEtSY!iG7t!b2h@!Jy%lYm9h^FJiK<>TEC}DxtVUnxZ0S;ENA6te-nydjKXv2t`gH5xxclv"
    "p7D~PB!?VCQUwOW_P_VRY{6D7r89%VoVlTBcL2TrxpbonY#QFuy&Frk8&57Ke$F;^-IH^?&MG%C7<5rx^G7$47>m_sN$^(L9"
    "U*K+dnH9CJHYEb$tpLJsEggtaInE*QKrg1R2UQdF}x;zBi(kGTgqc7_KU8q8a2d@Y#ocU^*y^fL&b#yVPBc2LuZopF&%Jh<l"
    "}kW&hf4%91Au!OYS+2CemEriJFDg838w?tR>|;2UR}+nVrg6-W<fZJ)3i{M!?9TNZ2Nwe-Q*1A2`|rU9L)H%rqO6OHw@2%h9"
    "$}%|I`vQE)u}JDesMSdp<T(iGm<&&d2Qrb{o%jpS0m7WxbocB{cste5KKY?v^a*B*;^j5}K;1smSFriLCfN<>vZCOM~VTdL2"
    "*WZb<|$w=1&jjb-0;S{xfyxJ~S<2x6o88cZMR(CIVl;5;`x%$hS0@%+KVE9Ywg15@50890;mVPY28{5g9<=tIf2?Q!5GmrhY"
    "qLOljpf0FfLx6|4E6F(W23+LX_nxktgL=Eyzf}gd@wofKuw93FPGq+^Xk9tODeLw;D>~$Ol~GjA96mTmso9GO>~>cl+nZL_C"
    "sZVRDT4h+%&HJ}H`XM<=ONhu8#9O{zgKy<7*apXx{LXE00~9>H$BBWtvSWdJ|(8!x-WtR+IC*DsCgajW(Jkpqf;N-F)m5V3V"
    "3WcA3W}4;e&Y*Si&XK<F=h;&w33uPkUZuXImKU{xSQM?kLffH0lGe!a%hyCUrP?hv9YeL13GwUbk-994N^0#pGzE^g2}XspW"
    ")MQ`)r)qiQ-F3#qGtxBU=;?5tJpx~2+g?`nlQB%?cZJ6M*(#Nz8<7ZdR|2YRDx<Ve8QMPk#p-PdGrUq^tFd}hy;T`V-nsjYk"
    "+@6w>|hd%)%$#RW4U)69^?bySRQj>I5!_~0-LTr0GDYr97-4&hH=QdpNZFE-Gl4n$pih_WWV*5AA;3p8H8sy&L`b@O<tc)w("
    "q*43mLrQlhT>VIQ^LL_mHoMD8P0cRfCTWe=K!t}Xdd5qCpw*x{zyzCI04tJytxIx9cXh3jjj&J2F0bn}BfEl(%}S(X>|!4l("
    "}v_mKT6wbK7^O3ZB@1g-U-Poa(25E>8p<Suv;t2n68oNcr(Xfc9w0B-8r2wIvdG=&EdOrMUcKw>sVbEP0)YA;Wv21N8uc1up"
    "WCTcIO&KLJdl4W!{=F;DpubY8G>w2#Lh_pV=B^UOgLLbg_|nbh~K9ing399ly2wY-s|sPU9fQAb)L+Y|*O?w{X|3pTQ<<0ol"
    "61c)5gKK-h^4x;$XuJuko3OTp9yzx{z1Z}O2zv69zZr1)yh96A@)$-x^l;LFDdplUQllOf3K6-e@4+`~q>e6GWh^Ie&_SP%b"
    "hI!we5msr-+E5@5tFWpNLqtg{XuF=u$viA+20_<HPX(fYVlPt@v#mCviI#Fa(NGzHBEPJ~qyWGW-Gf$VftgRe|ZsAJq#rmw$"
    "WgdvbTdy|sRsGvaG1M2j^gKKB6&kLnGPyr{#=)imZ&Ue{*l0EX_S!BmtSWJEH!(?Fm>TI16W9s$rvA!k$l#8XLWU=$lS8@(@"
    "g|d*8xQsKKC;}Sp>R3W4_>}=Ng%~ymu?}7)&LiD7n!?rJxjiM0~4XOlqm+7-V(4}J?hx%&L?*hO%g-JJ-MQg8ZCIe&#`5B0#"
    "-<p6XVTCmvAgE?6?$4+jT?4tik{S;csrXUPYl<<^3C6@#^neMUQk<j%iZ-YBIj*spQ+NDcF4HY|7*;s2ydR4-udChCgkQgUs"
    "as_i{eSwU=GMqceZbrh$`DGQTi-R7u9O6N4F%=@(|X*F<hABU}+Tk9<!q2mA&0{O>(EtGjB*fn8+4nY>k0Ui57=F*lrjxd@)"
    "Ux-qTCjX-ox{bKRMX6=u4Z7>Y*t||U}ydCE@m+`G8E+d&z$DkV3tIrNwFqebD6FPbs#sS|mu5w^6yCZ5(bcXIoyesf_e`Kn?"
    "-jYN@x$&X25o?r^;v~4iCJ%NihOWj<>_D%CZ>@}S&UNcmw@tNb6}>7+bE<eOHyM%iCX1+LT?=kf(>2SopYZmS;+W!!(Y<0Z`"
    "H7c7wbm_@S(<<JLaFU6cTIXW0wAd|g^j!W>j@nmcMgumXB!fpb3dke18M(Fh{Z0eY~zfLeVUtp+&5xU%<;OfX}g4lA)ACTa#"
    "k>^lHz*1bu|f?<HS&4NZmxfsE<&Y-338pFLfTjMybs@t8vauB>O3{5N^<G2WxYtt@<Pe+H&8xj6x1ZiK?O1B#%^ugK#3=DOT"
    "z>w5wSce_tTj99LT;Gn>)8EGr<?#JFN3_m*0)$QB?9uCqy!n$#AURL#V~17-NRrGf0_#kC!QiE25l?w|W!7Rs8ZTfsG@>jl-"
    "3&wB;M)tG9Ko4I7xVMwj}=~}|K-Ch~fel1&)YHY*#xHK*3@+<0**!%P0)gGfy0A6?UcO*vBz0*WkD?3-|1_;Ky5ZWpl-9mbC"
    ">Ou*xE929hCUZF+cU7jkRRe^~+nyHl&*4tr6t4kZ8aO(LNb=)Y^t5t-jWD|r`P7E|Mt7!6_qwH;I(1|W#VjTqyv_5VpkOo(4"
    "a*!T+|R9r`-u#Kr@dwNzU+4E9m}g-Z8wid)ygWrE+A1cjl{Oyc47LQ)_Nl6ocT=r@SKS3PBb<v=H?VWx}TPkf{sOsK?%3i7r"
    "kqhe2|dV8`-S1%M1l=W}S||Zc1sxZnc0}toG+IShg$aLR=9r{3`;V42^XJMQD2tk#%2PT28-g#%g3deEl&?EqU_Fw_TU7P%A"
    "m7uCzT}Cc3EDCpoqRmdC1l*wgh-<b8PWt(|A41nX4Voh~ry<1An4eqmlSkGUdfzD4Hm@^*jyZkJhg*xO$Tjw0MG?^n_AyzZ$"
    "#M6ergUh{%=UH-I&l!`Pkwf4FS+?&ES8v2^|+yP@%W_GyQWgOHr%(}qeR4nQmqoh}!;V9tdbv>pR;l5IWN>QCoU+&DbbAlo5"
    "j$-5f)W>0aI637?QT8zuKW=9NJeGkyGqGIbVO=p4RNy6lejHifc(L9roL#;28)cWIJ7L&3Gxc~Qjn)V?3i63Dc>$a^)I29i="
    "BvKyQNJX;k_&$(nfq0>dzmb97deLwi}@~@({x&=b))ZDpDX$TbEJwu=AmLpz6HbXweNy%O13N4{?X-2)qDJSktso~th{T8rJ"
    "DQpI3Ib&Sae;LK)qXF<)FKH|GN0}r$pJA@yqucWHf4|x5OE#!z@<_Oh_rs+dsErdAonzYFaV%KJilSA2u`P%b!%biOIZ1|Ez"
    "ZJMnJCjwPNCUJBo`L@WQJ&*e^H!xIZ7~7Iy=nM|Iaf#l_NQl<yQ*wsccYAEWJ#cmQk6PKC(XI<Mm_Jd|%LHYo7TS1TkTNSie"
    "^NxeI(mnVrDZ<v|odJ2OwrRyoZer2T(6Wc93WkdzmB4lK?*o1sjglUmsZ^LPw*d~Et=fy2P*zaNxvrJcCeK=Q-L@%A@ep;ZV"
    "xbePYh+VRI_*VK@?*-kr|A;j+7#q*~l2KmfJ*l*B)ExciV8B|0o-n<YsjUJb7c{Zpqg&MTHGM2P24ZT`svrI-oM5*k^9nyJQ"
    "Ew@2-G#QP@K~&56xC$I^j|>SBpc(P-SkCx@KnS3G@8B77j^l6+Oo&H-{iW9>2Xh_NDtjqmvW<gYhKDVwk&&c>7rga*1MXaKX"
    "mcDM1rAVj6*`i<KtGbt7$6x>Bd_{Z`D0KY^`t3M}LedZ_4NeeMp8Iy#4-rv!8VhO=r5?Xuql~G{;--t-KJSaj}K}=x@EKj3V"
    "%pOvf&%5Dz<e-9guOUQM>M)3t4TLjEUJkz3@&ZR?+3-}o2*QcC(88!HZdbh9gt)sOfnS8KA%JL~j;7EUt!IbG8PRo9sVl^sa"
    "|Rz7jk*A_uwzQi2HrOYI6dW{FWzl^%_K>Xj3JLU$TI(zijSg`(|`NX+fMMI{x-*gMzeMe5`u6v=<W%nuW4Z0drGw$3%$VLdm"
    "Whz&DM-gAIC@kFR_KzX`-4@Dh$00R#=DuVb6bxF(BK_4UzTgvlaj>2+F!s#qEM9l_=j)nP#TV;%F6Z6bpH9-BZ7NU4!&dm_X"
    "wuYzw2(>8N^&TaYhp%u6&Fje0Kpwq`<wp$4Rz5t?SWNeYc_QO1`IH%i7}dYZ0NE}IU{d1^QjYav{*`U{UB|~N;n;DGHvUMv$"
    "F<uf!Y59025!="
)


def _decode_word_list(blob: str) -> tuple[str, ...]:
    raw = zlib.decompress(base64.b85decode(blob.encode("ascii"))).decode("ascii")
    words: list[str] = []
    prev = ""
    i = 0
    n = len(raw)
    while i < n:
        prefix_len = int(raw[i])
        i += 1
        suffix_len = 5 - prefix_len
        word = prev[:prefix_len] + raw[i : i + suffix_len]
        i += suffix_len
        words.append(word)
        prev = word
    return tuple(words)


@lru_cache(maxsize=1)
def load_wordle_answer_words() -> tuple[str, ...]:
    """Return the curated ~2,315 common 5-letter English Wordle answer words."""
    return _decode_word_list(_ANSWERS_B85)


@lru_cache(maxsize=1)
def load_wordle_allowed_guesses() -> frozenset[str]:
    """Return the full ~11,500 allowed 5-letter English Wordle guesses (superset of answers)."""
    answers = load_wordle_answer_words()
    extras = _decode_word_list(_EXTRA_ALLOWED_B85)
    return frozenset((*answers, *extras))


__all__ = [
    "WORDLE_ALLOWED_GUESS_COUNT",
    "WORDLE_ANSWER_COUNT",
    "load_wordle_allowed_guesses",
    "load_wordle_answer_words",
]
